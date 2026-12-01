"""Paired deterministic tests for the standard mapping report skill."""

from skill import CANONICAL_NAME, FAIL_CLOSED_STATUS, execute


def main():
    # Object-shaped canonical payload
    obj = execute({"status": "mapped", "evidence": [{"id": "e1", "source": "s1", "topic": "t1"}], "notes": "n"})
    assert obj["status"] == "mapped", obj
    assert obj["source"] == CANONICAL_NAME
    assert obj["mappings"][0]["source"] == "s1"
    assert obj["mappings"][0]["topic"] == "t1"

    # List-shaped payload normalizes to the canonical object contract
    lst = execute([{"id": "e1", "topic": "t1"}])
    assert lst["status"] == "mapped", lst
    assert lst["evidence"][0]["id"] == "e1"
    assert lst["notes"] == "normalized_from_list"

    # Deterministic report id for identical evidence
    assert execute([{"id": "e1"}])["report_id"] == execute([{"id": "e1"}])["report_id"]

    # Fail-closed rejections
    bad = execute({"status": "mapped", "evidence": [], "sneaky": 1})
    assert bad["status"] == FAIL_CLOSED_STATUS and bad["reason"] == "unknown_field", bad
    empty = execute({"status": "mapped", "evidence": []})
    assert empty["status"] == FAIL_CLOSED_STATUS and empty["reason"] == "empty_content", empty
    truncated = execute('{"status": "mapped", "evidence": [{"id": "e1"')
    assert truncated["status"] == FAIL_CLOSED_STATUS and truncated["reason"] == "truncated_payload", truncated
    unclosed = execute('{"status": "mapped", "evidence": [1]]')
    assert unclosed["status"] == FAIL_CLOSED_STATUS and unclosed["reason"] == "unclosed_json", unclosed
    empty_text = execute("   ")
    assert empty_text["status"] == FAIL_CLOSED_STATUS and empty_text["reason"] == "empty_content", empty_text

    print("skill tests passed")


if __name__ == "__main__":
    main()
