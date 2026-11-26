# Project history

This document records the imported chat history for the
[Replicate Crypto Entry Strategy](https://chatgpt.com/share/6ae97c54-e768-83ed-920b-bfee56e7b46c)
conversation. The archived transcript and its machine-readable copy live in
`docs/history/`, under `chatgpt-6ae97c54-e768-83ed-920b-bfee56e7b46c.md` and
`.json`. References below use the message numbers in that transcript.

## Provenance

The transcript was recovered from the public share page on 2026-11-03
(Europe/London) via an unauthenticated HTTP fetch. The page embeds a React
Flight stream; the flattened `_N` references were resolved against the stream
table and the `linear_conversation` branch was read in order. The share carries
the title "Replicate Crypto Entry Strategy". 299 linear nodes were recovered,
of which 298 carry a message and 101 are visible text records. After excluding
six empty assistant text records, the meaningful transcript is 95 messages:
42 user and 53 assistant. 23 assistant `code` records are tool-call payloads,
not visible prose, and were omitted; 36 system, 76 tool, 12 `thoughts`, 25
`reasoning_recap` and 10 `model_editable_context` records were omitted as
hidden or internal. A Telegram bot token the user pasted was replaced in four
places with `[REDACTED_TELEGRAM_BOT_TOKEN]`.

## Requirements and design evolution

The conversation begins with the original strategy specification: a 24-hour
adaptive range formula over Binance BTC/ETH/SOL four-hour candles, with a
pullback/reclaim entry and two take-profit levels ([1](../history/chatgpt-6ae97c54-e768-83ed-920b-bfee56e7b46c.md#L1)). The
user then asks to monitor a scheduled task, and the assistant clarifies that
the local Python script and the scheduled task are separate trigger mechanisms
([2](...)-[8](...)). The user wants the terminal signal from the local script
fed into an AI second-stage assessment, keeping the script as the deterministic
trigger ([9](...), [17](...)).

Integration work proceeds through a second-stage assessor module, a Telegram
bot for delivery, and a correction when the AI initially rejected a valid local
setup ([16](...), [37](...), [42](...)). The user later requests TP1/TP2
hit tracking, collapsible asset headers, cleaner alert wording, and a live
candle ticker in each header ([29](...), [31](...), [40](...)). The final
portion shifts to deployment: file permissions under Flask, and a requirement
that AI commentary read `OPENAI_API_KEY` and `OPENAI_MODEL` from the process
environment, fail open without blocking signals or Telegram, and appear in the
dashboard rather than the initial Telegram message ([39](...), [41](...)).

## Confirmed user decisions

The user confirmed these choices during the conversation:

- The local Python script remains the source of truth for the trigger, with AI
  as a second-stage assessor rather than the primary signal ([17](...), [19](...)).
- Delivery is over Telegram via a bot, and the bot token should be regenerated
  after it was exposed in chat ([19](...), [22](...)).
- The system runs on an always-on PC rather than migrating off-machine
  ([27](...), [28](...)).
- TP1/TP2 target hits are tracked and notified once each ([29](...), [30](...)).
- Asset cards collapse by clicking anywhere on the header, and alert wording
  should read as trade events ([31](...), [33](...)).
- A compact live candle ticker sits between the asset name and price ([40](...)).
- AI commentary fails open, uses environment-provided keys, and stays out of
  the initial Telegram message ([41](...)).

## Historical unresolved points

The transcript closes without confirming several things:

- The assistant identified at [41](...) that the file as delivered still had a
  hard-coded `OPENAI_MODEL` fallback and still appended AI commentary to the
  initial Telegram message, contradicting the user's requested behavior. The
  chat ends with Ubuntu environment-variable setup ([42](...)) and does not
  record that the file was actually corrected.
- The assistant's descriptions of file contents and "latest" filenames evolved
  over the session as several `adaptive_crypto_dashboard*.py` variants were
  produced ([34](...), [36](...), [37](...)). Which file was ultimately run is
  not confirmed in the transcript.
- Historical assistant statements about implemented behavior (for example the
  TP1/TP2 tracker, persistence, hard-stop and breakout handling) are claims
  about the then-current files, not assertions about the current repository.
  They were not re-validated against the current codebase.

## Current-state differences

The repository has moved well past the Binance 24-hour adaptive range and the
AI second-stage assessor described in this chat. As documented today in
[README.md](../README.md), [NEURAL_STRATEGY.md](NEURAL_STRATEGY.md) and
[SMC_PRICE_GUIDE.md](SMC_PRICE_GUIDE.md), the system is a local paper-trading
dashboard using the Perky SMC Ultimate V5 Filtered strategy confirmed by the
published Parente 5/2 neural network, with Deribit-first market data and a
Binance fallback only where Deribit lacks the pair. Automatic entry requires a
qualified SMC plan plus a Parente BUY; exits come from stop, TP3, or a later
Parente SELL. Provider commentary is optional, search-free, and cannot
influence the deterministic execution. Those documented behaviors supersede
the earlier AI-gate and fail-open commentary recommendations in this
transcript; nothing here authorizes new feature work or overrides the current
repository behavior.
