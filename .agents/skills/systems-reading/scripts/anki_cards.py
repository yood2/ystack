"""Add approved Systems cards through AnkiConnect or export them for import."""

import argparse
import csv
from html import escape
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import sys


DECK = "Goated::Systems"
MODEL = "Basic"


class AnkiError(Exception):
    """AnkiConnect answered with an error."""


def request(action, **params):
    payload = json.dumps({"action": action, "version": 6, "params": params})
    connection = HTTPConnection("127.0.0.1", 8765, timeout=5)
    try:
        connection.request("POST", "/", payload, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ConnectionError(f"AnkiConnect returned HTTP {response.status}")
        envelope = json.load(response)
    finally:
        connection.close()

    if not isinstance(envelope, dict) or not {"result", "error"} <= envelope.keys():
        raise ConnectionError("Unexpected AnkiConnect response")
    if envelope["error"] is not None:
        raise AnkiError(envelope["error"])
    return envelope["result"]


def read_cards(path):
    cards = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cards, list) or not 1 <= len(cards) <= 5:
        raise ValueError("Expected one to five approved cards")

    fronts = set()
    for card in cards:
        for field in ("front", "back"):
            if not isinstance(card, dict) or not isinstance(card.get(field), str):
                raise ValueError(f"Each card needs a text {field}")
            if not card[field].strip():
                raise ValueError(f"Each card needs a nonempty {field}")
        front = card["front"].strip()
        if front in fronts:
            raise ValueError("Two approved cards have the same front")
        fronts.add(front)
    return cards


def write_tsv(path, cards):
    with path.open("x", encoding="utf-8", newline="") as stream:
        stream.write(f"#separator:Tab\n#html:false\n#notetype:{MODEL}\n#deck:{DECK}\n")
        stream.write("#columns:Front\tBack\n")
        writer = csv.writer(stream, delimiter="\t", quoting=csv.QUOTE_ALL)
        writer.writerows((card["front"], card["back"]) for card in cards)


def add_cards(cards):
    if DECK not in request("deckNames"):
        raise AnkiError(f"Deck {DECK} is missing from the open Anki collection")
    if len(request("modelTemplates", modelName=MODEL)) != 1:
        raise AnkiError(f"The {MODEL} note type must have a single card template")
    if not {"Front", "Back"} <= set(request("modelFieldNames", modelName=MODEL)):
        raise AnkiError(f"The {MODEL} note type needs Front and Back fields")

    rejected = 0
    for index, card in enumerate(cards, start=1):
        fields = {
            field: "<br>".join(escape(line) for line in card[field.lower()].split("\n"))
            for field in ("Front", "Back")
        }
        note = {
            "deckName": DECK,
            "modelName": MODEL,
            "fields": fields,
            "options": {"allowDuplicate": False},
        }
        try:
            note_id = request("addNote", note=note)
        except AnkiError as error:
            rejected += 1
            print(f"Card {index} rejected by Anki: {error}", file=sys.stderr, flush=True)
            continue
        except (OSError, HTTPException, ValueError) as error:
            raise AnkiError(
                f"Card {index} may have been added. Check Anki before retrying. {error}"
            ) from error

        if not isinstance(note_id, int) or isinstance(note_id, bool):
            raise AnkiError(
                f"Anki returned no note ID for card {index}. Check Anki before retrying."
            )
        print(f"Anki created note {note_id} for card {index}.", flush=True)
        card_ids = request("findCards", query=f"nid:{note_id}")
        if len(card_ids) != 1 or request("getDecks", cards=card_ids) != {DECK: card_ids}:
            raise AnkiError(
                f"Could not verify one card in {DECK} for note {note_id}. Check Anki before retrying."
            )
        print(f"Verified card {index} in {DECK}.", flush=True)

    return rejected == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cards", type=Path, help="JSON file with the approved fronts and backs")
    parser.add_argument("--tsv", type=Path, help="Export to a new TSV file instead of adding to Anki")
    args = parser.parse_args()

    try:
        cards = read_cards(args.cards)
        if args.tsv is not None:
            write_tsv(args.tsv, cards)
            print(f"Exported {len(cards)} card(s) to {args.tsv}")
        elif not add_cards(cards):
            return 1
    except (AnkiError, OSError, HTTPException, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
