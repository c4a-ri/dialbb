# Changelog

[日本語](Changelog-ja.md)

## 2.1.0

- Added multi-party dialogue support and sample apps in Japanese and English

- Added Unix timestamps (`start_time` and `end_time`) to user and system utterances in `dialogue_history`

- Enabled DialBB applications to act as user simulators

- Updated LLM simulator prompts and renamed the simulation tester's Python API to `do_test`

- Improved error messages for missing LLM API keys

- Updated placeholder handling in STN prompts

- Lowered the minimum LangChain version to `1.2.15`

## 2.0.2 (2026.10.1)

- Changed the default LLM to gpt-5.6-luna

- Created English documentation for the no-code tool

## 2.0.1 (2026.7.25)

- Bugs related to placeholders in prompts fixed

## 2.0.0 (2026.7.8)

- Added the following built-in blocks:

  - DST with LLM block

  - LLM dialogue block

  - Passage retrieval block for RAG

- Deprecated the following built-in blocks:

  - ChatGPT dialogue block

  - Japanese canonicalizer block

  - Simple canonicalizer block

  - LR-CRF understander block 

  - ChatGPT understander block

  - ChatGPT NER block

  - spaCy-based NER block

- Changed the sample apps to the following three:

  - LLM dialogue application

  - DST-STN application

  - RAG application

- STN Manager built-in block

  - Changed LLM calls to use LangChain

  - Changed it so `dialogue_history` can be accepted as input

- No-code tool

  - Changed it so LLM-based DST can be used instead of language understanding and named entity extraction

- Changed from Poetry to a uv-based setup

- Changed the default LLM to `gpt-5.4-nano`

- When not using the context DB, changed automatically generated `session_id` values to shorter strings.

- Changed it so environment variable settings can be loaded from `.env`.
## 1.2.4 (2026.5.21)

- No-code tool

  - Fixed an issue where API key settings were sometimes not applied immediately.

## 1.2.3 (2026.5.16)

- No-code tool

  - Fixed a bug where changes made in the scenario editor were not reflected immediately after saving.
  - Fixed a bug where user nodes were not arranged in priority order when aligning them in the scenario editor.
  - Fixed a bug in LLM settings

## 1.2.1 (2026.4.21)

- Simulation-based tester's bug fixed

- No-code tool

  - Allow specifying the maximum number of turns for simulation-based testing

  - Automatically adjust the canvas size in the scenario editor

## 1.2.0 (2026.4.4)

- No-code tool

  - Python-based scenario editor

  - Tester with a user simulator

  - Cautions can be specified in the configuration editing window

  - Default app changed

- Additional information is extracted from system utterances and stored in aux_data

- Main module changed to retain dialogue history

- ChatGPT Dialogue built-in block

  - Uses the dialogue history of the main module

- STN Manager built-in block

  Cautions for using ChatGPT can now be specified in the configuration

## 1.1.3 (2025.12.08)

- Conforms to Python 3.12 and 3.13

- ChatGPT Dialogue Builtin Block

  - Using gpt-5* other than gpt-5

  - Writing output aux_data in output sentence
  
- STN Manager Embedded Block

  - Using gpt-5* other than gpt-5

  - Logging in scenario functions

  - Writing output aux_data in output sentence

- No-code tool

  - LLM-based tester included

## 1.1.1 (2025.11.22)

- ChatGPT Dialogue Builtin Block

  - Bug fix related to placeholder replacement in prompts

  - Allows writing aux_data keys and the current date/time into prompt template placeholders

  - Default safety instructions added for improved safety when using ChatGPT

- STN Manager Embedded Block

  - Bug fix related to placeholder replacement in prompts

  - Modified to allow writing aux_data keys into prompt template placeholders

  - Default safety instructions added for improved safety when using ChatGPT

  - Fixed an issue where it would not proceed to a sub-dialogue after a skip transition

## 1.1.0 (2025.11.8)

- No-code tool

  - The installation procedure imporved

 - The appearance of the scenario editor enhanced

 - The default applications changed

 - The chat window implemented 

- Embedded block for ChatGPT Dialogue:

  - The `dialogue_history` placeholder removed 

- STN Manager Built-in Block:

  - Modified to allow specifying a prompt template when using ChatGPT for utterance generation and conditional judgment

  - In addition to the syntax sugar `$"..."`, `$...$` can now also be used

  - Introduced the `chatgpt/temperature_for_checking` parameter

  - Normalization of scenario strings

- Simulation-based tester introduced


## 1.0.4 (2025.7.31)

- Bugs in ChatGPT NER builtin block added fixed


## 1.0.3 (2025.4.27)

- STN Manager Builtin Block

  - Allows to skip twice at once

## 1.0.2 (2025.3.25)

- uninstall scripts improved

## 1.0.1 (2025.3.19)

- uninstall batch file added

## 1.0.0 (2025.3.17)

- Installation via pip enabled

- No-code tool added

- ChatGPT NER builtin block added

- Default GPT model changed to gpt-4o-mini

- Built-in condition function `_max_turns_in_state_exceeds` added to STN Manager block

## 0.10.0 (2024.1.6)

- License is changed to Apache License 2.0

- STN Manager Buitlin Block

  - Use `user_id` in dialogue history for multi-party dialogues

  - Storing context information in an external database allowed

- Input of `aux_data` in the test frontend enabled


## 0.9.0 (2024.11.9)

- Snips Understander builtin block deleted

- Whitespace Tokenzer builtin block deleted

- Sudachi Tokenzer builtin block deleted

- LR-CRF Understander Builtin Block added

- Sample applications using LR-CRF Understander Block (simple_ja, simple_en) added

- Sample applications using Snips Understander Block (network_ja, network_en) deleted

## 0.8.0 (2024.5.6)

- Change the default environment variable for setting the OpenAI API key to OPENAI_API_KEY.

- STN Manager Builtin Block

  - References to special variables and function calls within system utterances allowed.

  - Builtin generation and conditional functions using LLM (ChatGPT) prepared.

  - Syntactic sugars for embedded scenario functions prepared.

## 0.7.0 (2024.3.6)

- The Japanese experimental application changed so that it uses the ChatGPT language understander.

- The English experimental application added

- ChatGPT Understander Block added

- ChatGPT Dialogue Block changed (not backward compatible)

## 0.6.2 (2024.2.29)

- Bugs in docs fixed

## 0.6.1 (2023.12.22)

- Fixed a bug where the STN Manager block received nlu_result=None

- Supported update of OpenAI library (1.3.5)

## 0.6.0 (2023.8.17)

- Added built-in block for named entity extraction using spaCy/GiNZA
  - Added a usage example to sample_apps/lab_app_ja

- Added ChatGPT built-in block

- Prepared requirements.txt for each sample app

- Renamed dialbb/util/send_test_request.py to dialbb/util/send_test_requests.py

- Made it possible to launch run_server.py from directories other than DIALBB_HOME.

- Integrated the contents of sample_apps/lab_app_ja/README.md into the documentation

## 0.5.1 (2023.8.13)

- STN Manager built-in block

- Fixed a bug where a variable starting with \\# was not returning an empty string when it could not be instantiated

## 0.5.0 (2023.6.29)

- STN Manager built-in block
  - Introduction of subdialogue
  - Introduction of skip state
  - Introduction of request for confirmation utterance
  - Introduction of reactions

## 0.4.0 (2023.6.4)

- In the case of class API, do not modify the request destructively

- Changes in STN Manager built-in block
  - If the value of stop_dialogue in the request's aux_data is True, transition to #final_abort state
  - If the value of "rewind" in the request's "aux_data" is True, revert the dialogue state to the previous one and rewind the dialogue context
  - Changed to optionally select not to transition instead of default transition
  - If the value of "confidence" in the request's "aux_data" is below the "confidence_threshold" value in the configuration's "ask_repetition",
  - In cases where the confidence is below the threshold, do not perform a state transition, and use the utterance value of "ask_repetition" as the system utterance.
  
  - Change the behavior according to the configuration's reaction_to_silence when the input is a long silence
  
  - Implemented built-in scenario functions _confidence_is_low, _is_long_silence
  
  - Allow transition from prep state to a state that is not initial
  
  - Automatically add aux_data to context information
  
  - Add the most recent system utterance to context information
  
  - Fixed a bug where condition function with 0 arguments results in an error
  

## 0.3.0 (2023.4.13)

- Added built-in word segmentation block class. Consequently, the input to SNIPS Understander changed from strings to token sequences (not backward compatible)

## 0.2.1 (2022.12.1)

- Corrected mistakes in the documentation (5.2.2)

## 0.2.0 (2022.12.1)

- Interface changes in AbstractBlock (not backward compatible)

  - Changes to the arguments of the process method
	
  - Set default language to Japanese

- Changes to the STN Manager block

  - Exporting scenario graphs

  - Introduction of preparation state

- Enabled the use of Google Sheets

- Changed the test scenario format (not backward compatible)

- Column name changes for knowledge description for SNIPS Understander (not backward compatible)

- Support for n-best outputs in SNIPS Understander

## 0.1 (2022.8.9)

initial public version
