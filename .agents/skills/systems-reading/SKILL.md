---
name: systems-reading
description: Review one completed systems or C++ textbook reading session from the learner's notes, including DDIA and OSTEP. Use for a short closed-book quiz, feedback, and atomic causal flashcards for Goated::Systems.
---

# Review one reading session

Use the notes from today's part of the chapter. Accept pasted notes or a referenced note. If a note spans several sessions and today's section is unclear, ask which part they read. Use any recall notes or corrections the learner supplies. Keep the session short.

1. **Quiz first.** Ask one short batch of closed-book questions, usually 3–5. Sample the section's main ideas. Ask how a mechanism works, what breaks without it, or when a trade-off matters. Use the AWS broker or a C++ example when the supplied notes support the connection. Send the questions and wait for the learner to answer before showing feedback, explanations, or card drafts.
2. **Review the answers.** Briefly identify what the learner explained well and where the causal chain is missing or mistaken. If notes or answers leave a material claim uncertain, flag the specific claim and ask the learner to check it with you. Hold any card that depends on that claim until you resolve it together. Continue with the material you can support.
3. **Draft cards.** Aim for 3–5 cards when the material supports it, with a hard cap of five across the session. Include important ideas the learner recalled correctly so they stay in rotation, alongside gaps you resolved together. Give the session's major ideas broad coverage. If the cap leaves a major idea uncovered, name it briefly instead of packing it into another card. Show the exact fronts and backs before adding anything to Anki.

## Card format

Use one self-contained question and one short answer per card. Test a single mechanism, failure mode, or trade-off. The back should explain the cause well enough to grade the answer. Split independently gradable ideas, leave multi-concept synthesis for mock interviews, and skip definition trivia.

For example, split an in-memory hash index's effect on reads from the work needed after a restart.

- **Front** Why does an in-memory hash index speed up point lookups in an append-only log?\
  **Back** It maps each key to the byte offset of its latest record, so a lookup can seek to that record without scanning the log.
- **Front** If an append-only log's hash index exists only in RAM, why must the engine scan the log after restarting?\
  **Back** The restart loses the key-to-offset map. Replaying the persisted records reconstructs the latest offset for each key.

## Add approved cards

Add only the cards the learner approves, using the exact approved wording. Save them as a temporary JSON array of objects with `front` and `back` string fields. Run `python3 scripts/anki_cards.py /path/to/cards.json` with the script path resolved relative to this skill. It uses the existing `Goated::Systems` deck and Anki's single-card `Basic` note type through local AnkiConnect. Report which cards were verified in the deck and any rejections.

If AnkiConnect is unavailable, run the same helper with `--tsv /path/to/systems-cards.tsv`. If you can operate Anki Desktop, import the file there. In the preview, confirm the existing `Goated::Systems` deck, the one-card `Basic` type and its Front/Back fields, and the setting to skip existing notes. Check the import results. If manual import is needed, share the file and these settings. After an interrupted add, check the deck for any uncertain result before retrying or exporting the remaining cards.
