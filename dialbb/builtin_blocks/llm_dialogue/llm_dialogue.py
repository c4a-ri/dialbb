#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright 2024-2025 C4A Research Institute, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# llm_dialogue.py
#   performs dialogue using various LLMs via LangChain
#   LangChainを用いて様々なLLMで対話

__author__ = 'Mikio Nakano'
__copyright__ = 'C4A Research Institute, Inc.'

import os
import sys
import traceback
import datetime
from typing import Dict, Any, List, Union, Tuple
from dialbb.util.llm import init_chat_model
from dialbb.abstract_block import AbstractBlock
from dialbb.builtin_blocks.util import extract_aux_data
from dialbb.util.error_handlers import abort_during_building
from dialbb.lib.multi_party.events import JOINED, LEFT, SILENCE
import re

from dialbb.util.globals import CHATGPT_INSTRUCTIONS

DIALOGUE_HISTORY_OLD_TAG: str = '@dialogue_history'
DIALOGUE_HISTORY_TAG: str = '{dialogue_history}'
CURRENT_TIME_TAG: str = '{current_time}'
DIALOGUE_UP_TO_NOW = {"ja": "現在までの対話", "en": "Dialogue up to now"}
DEFAULT_LLM: str = "gpt-5.6-luna"

REMAINING_TAGS_PATTERN = re.compile(r"\[\[\[[^\]]*\{[A-Za-z0-9_]+\}[^\]]*\]\]\]", re.DOTALL)

class LLMDialogue(AbstractBlock):
    """
    performs dialogue using various LLMs via LangChain
    """

    def __init__(self, *args):
        super().__init__(*args)

        self._streaming = self.block_config.get("streaming", False)
        if not isinstance(self._streaming, bool):
            raise ValueError("llm_dialogue.streaming must be a boolean")
        self._model = self.block_config.get("model", DEFAULT_LLM)
        self._temperature = self.block_config.get("temperature", 0.7)
        self._language = self.config.get("language", 'en')
        self._instruction = self.block_config.get("instruction", CHATGPT_INSTRUCTIONS[self._language])
        self.user_name: str = self.block_config.get("user_name", 'ユーザ' if self._language == 'ja' else "User")
        self.system_name: str = self.block_config.get("system_name", 'システム' if self._language == 'ja' else "System")
        multi_party = self.block_config.get("multi_party", False)
        if not isinstance(multi_party, (bool, dict)):
            abort_during_building("multi_party must be a mapping or a boolean")
        self._multi_party = isinstance(multi_party, dict) or multi_party is True
        # Boolean configurations remain supported for existing applications.
        multi_party_config = multi_party if isinstance(multi_party, dict) else self.block_config
        self._turn_taking_strategy = multi_party_config.get("turn_taking_strategy")
        self._turns_to_wait = multi_party_config.get("turns_to_wait", 1)
        self._silence = multi_party_config.get("silence")
        required = multi_party_config.get("required_participants", [])
        if not isinstance(required, list) or not all(isinstance(name, str) and name for name in required):
            abort_during_building("multi_party.required_participants must be a list of user IDs")
        self._required_participants = set(required)
        self._started_sessions = set()
        if self._multi_party and self._turn_taking_strategy is not None:
            if self._turn_taking_strategy not in ("after_all_other_speak", "wait_n_turns"):
                abort_during_building("unknown turn_taking_strategy: " + str(self._turn_taking_strategy))
            if not isinstance(self._turns_to_wait, int) or self._turns_to_wait < 1:
                abort_during_building("turns_to_wait must be a positive integer")
        prompt_template_file: str = self.block_config.get("prompt_template", "")
        if not prompt_template_file:
            abort_during_building("prompt template file is not specified")
        filepath: str = os.path.join(self.config_dir, prompt_template_file)
        with open(filepath, encoding='utf-8') as fp:
            self._prompt_template = fp.read()
        if self._prompt_template.find(DIALOGUE_HISTORY_TAG) >= 0 \
           or self._prompt_template.find(DIALOGUE_HISTORY_OLD_TAG) >= 0:
            abort_during_building("The format of the prompt template is obsolete. " +
                                  "The 'dialogue_history' tag is no longer necessary.")
        try:
            if self._model.startswith('gpt-5') or self._model.startswith('openai:gpt-5'):
                self.log_warning("Note that temperature can't be specified for GPT-5x.")
                self._llm = init_chat_model(self._model)
            else:
                self._llm = init_chat_model(self._model, temperature=self._temperature)
        except ImportError:
            abort_during_building(
                "langchain and the provider integration packages must be installed. "
                "Required packages depend on the model provider, for example "
                "langchain-openai, langchain-google-genai, or langchain-huggingface."
            )
        except Exception as e:
            abort_during_building(f"Failed to initialize chat model '{self._model}': {e}")

    def process(self, input_data: Dict[str, Any], session_id: str) -> Union[Dict[str, Union[dict, Any]], str]:
        dialogue_history = input_data.get("dialogue_history")
        if not dialogue_history:
            self.log_error("dialogue_history is not specified as input in the block configuration.")
        aux_data = input_data.get("aux_data", {})
        if aux_data is None:
            aux_data = {}
        if self._multi_party and len(dialogue_history) == 1:
            self._started_sessions.discard(session_id)
        if self._multi_party and session_id not in self._started_sessions:
            participants = self._get_participants(dialogue_history, aux_data)
            if self._required_participants <= participants:
                self._started_sessions.add(session_id)
                system_utterance = self.block_config.get("first_system_utterance", "")
            else:
                system_utterance = ""
            final = False
        elif len(dialogue_history) == 1:
            system_utterance = self.block_config.get("first_system_utterance", "")
            final = False
        elif self._multi_party and not self._should_respond(dialogue_history, aux_data):
            system_utterance = ""
            final = False
        elif self._streaming:
            aux_data = dict(aux_data)
            messages = self._build_messages(dialogue_history, aux_data, session_id)
            aux_data["system_utterance_stream"] = self._stream_utterance(
                messages, aux_data, input_data.get("_stream_cancel_event"))
            return {"system_utterance": "", "aux_data": aux_data, "final": False}
        else:
            system_utterance, aux_data, final = self.generate_system_utterance(dialogue_history, aux_data, session_id)
        silence = self._silence
        if silence and system_utterance and system_utterance.strip().strip('「」') == silence:
            system_utterance = ""
        return {"system_utterance": system_utterance,
                "aux_data": aux_data,
                "final": final}

    @staticmethod
    def _get_participants(dialogue_history, aux_data):
        """Use the latest membership snapshot, including an explicitly empty list."""
        if "participants" in aux_data:
            return set(aux_data["participants"])
        for turn in reversed(dialogue_history):
            turn_aux = turn.get("aux_data") or {}
            if "participants" in turn_aux:
                return set(turn_aux["participants"])
        return set()

    def _should_respond(self, dialogue_history, aux_data):
        """Decide whose turn it is from the session's existing dialogue history."""
        if aux_data.get("no_response_required"):
            return False
        if self._is_silence(dialogue_history[-1]):
            return True
        if not dialogue_history[-1].get("utterance"):
            return False
        if self._turn_taking_strategy is None:
            return True
        turns_since_last_response = []
        for turn in reversed(dialogue_history):
            if turn["speaker"] == "system" and turn.get("utterance"):
                break
            if (turn["speaker"] == "user" and turn.get("utterance")
                    and turn["utterance"] not in (JOINED, LEFT) and not self._is_silence(turn)):
                if turn.get("user_id") != self.system_name:
                    turns_since_last_response.append(turn)
        if self._turn_taking_strategy == "wait_n_turns":
            return len(turns_since_last_response) >= self._turns_to_wait
        participants = self._get_participants(dialogue_history, aux_data)
        participants.discard(self.system_name)
        speakers = {turn.get("user_id") for turn in turns_since_last_response}
        return bool(participants) and participants <= speakers

    @staticmethod
    def _is_silence(turn):
        return turn.get("speaker") == "user" and turn.get("user_id") == "" and turn.get("utterance") == SILENCE

    @staticmethod
    def get_current_time_string(language: str) -> str:
        now = datetime.datetime.now()
        if language == 'ja':
            weekdays = ["月", "火", "水", "木", "金", "土", "日"]
            date_str = now.strftime("%Y年%m月%d日")
            time_str = now.strftime("%H時%M分%S秒")
            weekday_str = weekdays[now.weekday()]
            result: str = f"{date_str}（{weekday_str}） {time_str}"
        else:
            result = now.strftime("%A, %B %d, %Y %I:%M:%S %p")
        return result

    def _build_messages(
            self,
            dialogue_history: List[Dict[str, str]],
            aux_data: Dict[str, Any],
            session_id: str
    ) -> list[dict[str, str]]:
        language = self.config.get("language", 'en')
        prompt = self._prompt_template
        prompt = prompt.replace(CURRENT_TIME_TAG, self.get_current_time_string(language))
        reserved = ()
        if self._multi_party:
            reserved = ("system_name", "silence")
            prompt = prompt.replace("{system_name}", str(self.system_name))
            if self._silence:
                prompt = prompt.replace("{silence}", str(self._silence))
        if aux_data:
            for aux_data_key, aux_data_value in aux_data.items():
                if aux_data_key not in reserved:
                    prompt = prompt.replace("{" + aux_data_key + "}", str(aux_data_value))
        prompt = REMAINING_TAGS_PATTERN.sub("", prompt)
        prompt = prompt.replace('[[[', "")
        prompt = prompt.replace(']]]', "")
        dialogue_history_string: str = ""
        for turn in dialogue_history:
            if turn['utterance'] == '':
                continue
            if turn["speaker"] == 'user':
                if self._multi_party:
                    dialogue_history_string += f"{turn.get('user_id', self.user_name)}: {turn['utterance']}\n"
                else:
                    dialogue_history_string += f"{self.user_name}: {turn['utterance']}\n"
            else:
                dialogue_history_string += f"{self.system_name}: {turn['utterance']}\n"
        if prompt.find(DIALOGUE_HISTORY_TAG) >= 0:
            prompt = prompt.replace(DIALOGUE_HISTORY_TAG, dialogue_history_string)
        elif prompt.find(DIALOGUE_HISTORY_OLD_TAG) >= 0:
            prompt: str = prompt.replace(DIALOGUE_HISTORY_OLD_TAG, dialogue_history_string)
        else:
            prompt += f"\n#{DIALOGUE_UP_TO_NOW[language]}\n\n{dialogue_history_string}"

        if self._is_silence(dialogue_history[-1]):
            prompt += ("\nしばらく誰も話していません。あなたが会話を再開する番です。"
                       "直前の話に反応するか、新しい話題や質問を短く発話してください。"
                       "今回は黙るのではなく、発話の本文だけを返してください。"
                       if language == 'ja' else
                       "\nNo one has spoken for a while. It is your turn to resume the conversation. "
                       "Reply briefly to the previous topic or ask a new question. Return only your utterance.")

        messages = []
        messages.append({'role': "system", "content": self._instruction})
        messages.append({'role': "user", "content": prompt})
        self.log_debug("messages: " + str(messages), session_id=session_id)

        return messages

    def generate_system_utterance(self, dialogue_history, aux_data, session_id):
        messages = self._build_messages(dialogue_history, aux_data, session_id)
        # call LLM
        try:
            response = self._llm.invoke(messages)
            generated_utterance = response.content if hasattr(response, 'content') else str(response)
            if type(generated_utterance) != str:  # gemini-3.1-flash-lite
                generated_utterance = generated_utterance[0]['text']
        except Exception as e:
            self.log_error("LLM Error: " + traceback.format_exc())
            sys.exit(1)
        self.log_debug("generated system utterance: " + generated_utterance, session_id=session_id)
        system_utterance, aux_data_to_update = extract_aux_data(generated_utterance)
        aux_data.update(aux_data_to_update)
        return system_utterance.strip(), aux_data, False

    def _stream_utterance(self, messages, aux_data, cancel_event):
        """Yield speakable sentences; preserve silence and auxiliary suffix rules."""
        generated = ""
        emitted = 0
        stream = iter(self._llm.stream(messages))
        try:
            while cancel_event is None or not cancel_event.is_set():
                try:
                    chunk = next(stream)
                except StopIteration:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    return
                content = getattr(chunk, "content", chunk)
                if isinstance(content, list):
                    content = "".join(
                        part if isinstance(part, str) else str(part.get("text", ""))
                        for part in content
                        if isinstance(part, str) or isinstance(part, dict) and part.get("type", "text") == "text")
                if not isinstance(content, str):
                    continue
                generated = (generated + content).lstrip()
                # Never publish a suffix that may be auxiliary data.
                safe = generated.split("(", 1)[0]
                # A complete silence marker (possibly quoted) must not be spoken.
                if self._silence and self._silence.startswith(safe.strip().strip('「」')):
                    continue
                while cancel_event is None or not cancel_event.is_set():
                    match = re.search(r"[。．!?！？\n]|\.(?=\s)", safe[emitted:])
                    if match is None:
                        break
                    end = emitted + match.end()
                    text = safe[emitted:end]
                    emitted = end
                    if text.strip():
                        yield text
            if cancel_event is not None and cancel_event.is_set():
                return
            utterance, updates = extract_aux_data(generated)
            aux_data.update(updates)
            if self._silence and utterance.strip().strip('「」') == self._silence:
                return
            remainder = utterance[emitted:]
            if remainder.strip():
                yield remainder
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                close()
