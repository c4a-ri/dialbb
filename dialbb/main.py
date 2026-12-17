#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Copyright 2024-2026 C4A Research Institute, Inc.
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
# dialbb.py
#   main dialogue processor
#   メイン対話処理

__author__ = 'Mikio Nakano'
__copyright__ = 'C4A Research Institute, Inc.'

import copy
import dataclasses
from itertools import count
from threading import Lock
import time
from pathlib import Path
from typing import Callable, Dict, Any, List
import importlib
import yaml
import sys
import hashlib
import os
from dotenv import load_dotenv

from dialbb.util.context_db import ContextDB
from dialbb.util.globals import DEBUG
from dialbb.abstract_block import AbstractBlock
from dialbb.util.error_handlers import abort_during_building
from dialbb.util.logger import configure_dialbb_logging, get_logger


ANY_FLAG: str = "Any"
CONFIG_KEY_FLAGS_TO_USE: str = "flags_to_use"
CONFIG_KEY_LANGUAGE: str = "language"
KEY_SESSION_ID: str = 'session_id'
KEY_USER_UTTERANCE: str = 'user_utterance'
KEY_BLOCK_CLASS: str = 'block_class'
KEY_HISTORY: str = 'history'
KEY_SESSION_DATA: str = 'session_data'
CONFIG_DIR: str = ""

# Preserve the existing streams and flush each line, including in the MM server.
# Embedded callers may supply streams without reconfigure() (e.g. StringIO).
for _stream in (sys.stdout, sys.stderr):
    if callable(getattr(_stream, "reconfigure", None)):
        _stream.reconfigure(encoding='utf-8', line_buffering=True)


@dataclasses.dataclass
class BlockInfo:
    """
    block object and config
    ブロックオブジェクトとconfig
    """
    block_object: AbstractBlock
    block_config: Dict[str, Any]


class DialogueProcessor:
    """
    main class of DialBB dialogue processor
    DialBB対話処理のメインクラス
    """

    __version__ = '2.1.0'

    config = {}

    def __init__(self, config_file: str, additional_config: Dict[str, Any] = None):
        """
        creates a DialBB application
        DialBBのアプリケーションを作成
        :param config_file: config file for the application
        :param additional_config: additional configuration
        """

        #load_dotenv()

        # from pathlib import Path
        # import dotenv
        # from dotenv import find_dotenv

        env_path = Path.cwd() / ".env"
        load_dotenv(env_path)
        configure_dialbb_logging()

        # print("cwd:", Path.cwd())
        # print("find_dotenv:", find_dotenv())
        # print("dotenv file:", dotenv.__file__)
        #
        # loaded = load_dotenv()
        # print("loaded:", loaded)
        #
        # print("OPENAI_API_KEY:", os.getenv("OPENAI_API_KEY"))
        # print(os.getcwd())
        # print(os.environ['OPENAI_API_KEY'])

        print(f"Starting an application with DialBB {self.__version__}.")
        # read config file configファイルの読み込み
        print("Reading application config file.")
        try:
            with open(config_file, encoding='utf-8') as file:
                config: Dict[str, Any] = yaml.safe_load(file)
        except Exception as e:
            raise abort_during_building(f"can't read config file: {config_file}. " + str(e))
        if additional_config:
            config.update(additional_config)
        self._language = config.get(CONFIG_KEY_LANGUAGE, 'en')

        # add directory of config file to PYTHONPATH
        # configファイルのディレクトリをPYTHONPATHに入れる
        global CONFIG_DIR
        CONFIG_DIR = os.path.dirname(config_file)
        sys.path.append(CONFIG_DIR)
        sys.path.append(os.path.join(os.path.dirname(__file__), "builtin_blocks"))

        # create dialbb dialogue processor
        # DialBBの対話処理器を作成
        print("creating dialbb dialogue processor.")
        self._blocks: List[BlockInfo] = []
        self._block_configs = config.get("blocks")
        if self._block_configs is None:
            raise Exception("no block descriptions in config.")
        for block_config in self._block_configs:
            print(f"creating block '{block_config['name']}' whose class is {block_config[KEY_BLOCK_CLASS]}.")
            block_module_name, block_class_name = block_config[KEY_BLOCK_CLASS].rsplit(".", 1)
            component_module = importlib.import_module(block_module_name)
            block_class = getattr(component_module, block_class_name)
            block_object = block_class(block_config, config, CONFIG_DIR)  # create block (instance of block class)
            if not isinstance(block_object, AbstractBlock):
                raise Exception(f"{block_config[KEY_BLOCK_CLASS]} is not a subclass of AbstractBlock.")
            if getattr(block_object, "_streaming", False):
                if (block_config is not self._block_configs[-1]
                        or block_config.get("output", {}).get("system_utterance") != "system_utterance"
                        or block_config.get("output", {}).get("aux_data") != "aux_data"):
                    raise ValueError("Streaming LLMDialogue must be last and map system_utterance and aux_data directly")
            block = BlockInfo(block_object=block_object, block_config=block_config)
            self._blocks.append(block)
        # todo check the formats of input of the first block and output of the last block

        context_db_config = config.get("context_db")
        self._use_context_db: bool = True if context_db_config else False

        if self._use_context_db:
            self._context_db = ContextDB(context_db_config)
        else:
            self._sessions2histories: Dict[str, List[Dict[str, Any]]] = {}
            self._sessions2data: Dict[str, Dict[str, Any]] = {}
        self._session_count = count(1)
        self._session_locks = tuple(Lock() for _ in range(64))
        self._active_streams: dict[str, object] = {}

        self._logger = get_logger("main")

    def _save_session(self, session_id: str, history: List[Dict[str, Any]],
                      session_data: Dict[str, Any]) -> None:
        if self._use_context_db:
            self._context_db.add_fields(session_id, {KEY_HISTORY: history, KEY_SESSION_DATA: session_data})
        else:
            self._sessions2histories[session_id] = history
            self._sessions2data[session_id] = session_data

    def _load_session(self, session_id: str) -> Dict[str, Any]:
        if self._use_context_db:
            return self._context_db.get_fields(session_id, (KEY_HISTORY, KEY_SESSION_DATA))
        return {
            KEY_HISTORY: self._sessions2histories[session_id],
            KEY_SESSION_DATA: self._sessions2data.get(session_id, {}),
        }

    @classmethod
    def get_config(cls):
        return cls.config


    def _generate_session_id(self) -> str:
        """
        create new session id string by hashing
        :return: session id string
        """

        if self._use_context_db:
            data = str(time.time())
            hash_object = hashlib.sha256(data.encode())
            session_id = hash_object.hexdigest()
        else:
            session_id = "dialbb_session" + str(next(self._session_count))
        return session_id

    def process(self, request: Dict[str, Any], initial: bool = False, *, cancel_event=None) -> Dict[str, Any]:
    def process(self, request: Dict[str, Any], initial: bool = False, *,
                accept_response: Callable[[Dict[str, Any]], bool] | None = None) -> Dict[str, Any] | None:
        """
        main process of DialBB application
        DialBBのメインプロセス．詳細はドキュメント参照
        :param request: request for each dialogue turn (including user utterance)
                        各ターンでのリクエスト (ユーザ発話を含む）
        :param initial: whether this is the first turn
                        最初のターンかどうか
        :param cancel_event: optional threading.Event for stopping streaming generation
        :return: a dictionary. With streaming enabled, aux_data contains a
                 synchronous system_utterance_stream generator. Consume or close
                 it before the next turn; its finalizer commits history and session_data.
        :param accept_response: optional callback to accept the response before saving the turn
        :return: response including system utterance, or None if the callback rejects the turn
                 レスポンス　（システム発話を含む）
        """

        blackboard = copy.deepcopy({key: value for key, value in request.items() if key != KEY_SESSION_DATA})
        session_id = self._generate_session_id() if initial else blackboard[KEY_SESSION_ID]
        # Keep the read, block processing, and save together for concurrent turns.
        with self._session_locks[hash(session_id) % len(self._session_locks)]:
            if session_id in self._active_streams:
                raise RuntimeError("Consume or close the previous response stream before the next turn")
            return self._process_turn(blackboard, session_id, initial, cancel_event)
            return self._process_turn(blackboard, session_id, initial, accept_response)

    def _process_turn(self, blackboard: Dict[str, Any], session_id: str, initial: bool, cancel_event=None) -> Dict[str, Any]:
    def _process_turn(self, blackboard: Dict[str, Any], session_id: str, initial: bool,
                      accept_response: Callable[[Dict[str, Any]], bool] | None) -> Dict[str, Any] | None:
        if initial:  # first turn
            self._log_info(f"new session started.", session_id=session_id)
            blackboard[KEY_SESSION_ID] = session_id
            blackboard['user_utterance'] = ""
            history: List[Dict[str, Any]] = []
            blackboard[KEY_SESSION_DATA] = {}
        else:
            self._log_info(f"existing session continues.", session_id=session_id)
            session_info = self._load_session(session_id)
            history = (copy.deepcopy(session_info[KEY_HISTORY]) if accept_response is not None
                       else session_info[KEY_HISTORY].copy())
            blackboard[KEY_SESSION_DATA] = copy.deepcopy(session_info.get(KEY_SESSION_DATA, {}))
            aux_data = blackboard.get('aux_data')
            if isinstance(aux_data, dict) and isinstance(aux_data.get('spoken_string'), str):
                for index in range(len(history) - 1, -1, -1):
                    turn = history[index]
                    if turn.get('speaker') == 'system':
                        history[index] = {**turn, 'utterance': aux_data['spoken_string']}
                        break
        self._log_debug(f"blackboard: " + str(blackboard), session_id=session_id)

        user_utterance_time = time.time()
        history.append({"speaker": "user",
                        "user_id": blackboard.get('user_id', ""),
                        "aux_data": blackboard.get('aux_data', {}),
                        "utterance": blackboard['user_utterance'],
                        "start_time": user_utterance_time,
                        "end_time": user_utterance_time})
        blackboard['dialogue_history'] = history

        # each block process blackboard
        for block in self._blocks:
            input_to_block = {}
            for key_in_input, key_in_blackboard in block.block_config['input'].items():
                if key_in_blackboard not in blackboard:
                    self._log_warning(f"key '{key_in_blackboard}' is not in the blackboard.", session_id=session_id)
                input_to_block[key_in_input] = blackboard.get(key_in_blackboard, None)
            if getattr(block.block_object, "_streaming", False):
                input_to_block["_stream_cancel_event"] = cancel_event
            # call each block's process method
            output_from_block = block.block_object.process(input_to_block, session_id=session_id)
            for key_in_output, key_in_blackboard in block.block_config['output'].items():
                # check if all keys are in the output
                if key_in_output not in output_from_block:
                    self._log_error(f"key '{key_in_output}' is not in the output from the block.", session_id=session_id)
                    sys.exit(1)
                value = output_from_block[key_in_output]
                if key_in_blackboard == KEY_SESSION_DATA and not isinstance(value, dict):
                    raise TypeError(f"Block {block.block_config['name']} must output a dictionary for session_data.")
                blackboard[key_in_blackboard] = value
            self._log_debug(f"blackboard: " + str(blackboard), session_id=session_id)

        system_utterance_time = time.time()
        history.append({"speaker": "system",
                        "aux_data": blackboard.get('aux_data', {}),
                        "utterance": blackboard.get('system_utterance', ""),
                        "start_time": system_utterance_time,
                        "end_time": system_utterance_time})
        # create response from the blackboard
        response = {"system_utterance": blackboard.get('system_utterance', ""),
                    "session_id": blackboard['session_id'],
                    "user_id": blackboard['user_id'],
                    "final": blackboard.get('final', False),
                    "aux_data": blackboard.get("aux_data", {})}

        stream = (response.get("aux_data") or {}).get("system_utterance_stream")
        if stream is None:
            history.append({"speaker": "system", "aux_data": response["aux_data"],
                            "utterance": response["system_utterance"]})
            self._save_session(session_id, history, blackboard[KEY_SESSION_DATA])
        else:
            ticket = object()
            self._active_streams[session_id] = ticket
            wrapped = self._record_stream(stream, response, history, blackboard[KEY_SESSION_DATA],
                                          session_id, ticket, cancel_event)
            # Prime only the finalizer. LLM/network work still starts on iteration.
            next(wrapped)
            response["aux_data"]["system_utterance_stream"] = wrapped
        if accept_response is not None and not accept_response(response):
            return None
        self._save_session(session_id, history, blackboard[KEY_SESSION_DATA])
        return response

    def _record_stream(self, stream, response, history, session_data, session_id, ticket, cancel_event):
        parts = []
        try:
            yield None  # consumed internally by process()
            while cancel_event is None or not cancel_event.is_set():
                try:
                    text = next(stream)
                except StopIteration:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    break
                parts.append(text)
                yield text
        finally:
            try:
                stream.close()
            finally:
                with self._session_locks[hash(session_id) % len(self._session_locks)]:
                    if self._active_streams.get(session_id) is ticket:
                        try:
                            aux_data = {key: value for key, value in response["aux_data"].items()
                                        if key != "system_utterance_stream"}
                            response["aux_data"].pop("system_utterance_stream", None)
                            response["system_utterance"] = "".join(parts).strip()
                            history.append({"speaker": "system", "aux_data": copy.deepcopy(aux_data),
                                            "utterance": response["system_utterance"]})
                            self._save_session(session_id, history, session_data)
                        finally:
                            del self._active_streams[session_id]

    def _log_debug(self, message: str, session_id: str = "unknown") -> None:
        self._logger.debug(f"session: {session_id}, {message}")

    def _log_info(self, message: str, session_id: str = "unknown") -> None:
        self._logger.info(f"session: {session_id}, {message}")

    def _log_warning(self, message: str, session_id: str = "unknown") -> None:
        self._logger.warning(f"session: {session_id}, {message}")

    def _log_error(self, message: str, session_id: str = "unknown") -> None:
        self._logger.error(f"session: {session_id}, {message}")
        if DEBUG:
            raise Exception(message)





