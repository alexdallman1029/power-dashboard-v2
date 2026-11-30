"""The duplicate-send guard and the quiet logs."""
import json
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import billing.send_bills as sb

YM = "2026-09"
# made-up numbers only: real rent never goes in this public repo
FAKE_RENT = {"greeting": "Hello.", "payment": "Pay somehow.", "sites": {
    "East Site": {"base_rent": 1000, "extra_person": 100, "internet_per_person": 10},
    "West Site": {"base_rent": 1000, "extra_person": 100, "internet_per_person": 10},
    "Yurt": {"base_rent": 900, "internet_per_person": 10, "storage": 40},
    "Airstream": {"idle": True}}}
PHONES = {"East Site": "+15550000001", "West Site": "+15550000002", "Yurt": ["+15550000003", "+15550000004"]}


def run(log_path, *flags, fail_for=None, capsys=None):
    sent = []

    def fake_send(to, body):
        if fail_for and to == fail_for:
            raise RuntimeError("HTTP 400. Twilio error 21211: bad number")
        sent.append(to)

    env = {"TENANT_PHONES": json.dumps(PHONES), "RENT_CONFIG": json.dumps(FAKE_RENT)}
    argv = ["send_bills", "--send", "--mode", "tenants", "--ym", YM, *flags]
    with mock.patch.object(sb, "SENT_LOG", log_path), mock.patch.object(sb, "send_sms", fake_send), \
         mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv):
        code = sb.main()
    return sent, code


def test_second_run_skips_everyone_already_sent():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    first, code1 = run(log)
    assert code1 == 0
    assert sorted(first) == ["+15550000001", "+15550000002", "+15550000003", "+15550000004"]  # East, West, Yurt's two
    second, code2 = run(log)
    assert second == [] and code2 == 0   # nothing sent twice


def test_force_sends_again():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    run(log)
    again, _ = run(log, "--force")
    assert len(again) == 4


def test_a_failure_is_not_recorded_so_only_it_is_retried():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    first, code = run(log, fail_for="+15550000002")
    assert code == 1 and "+15550000002" not in first and len(first) == 3
    retry, code2 = run(log)
    assert retry == ["+15550000002"] and code2 == 0


def test_the_log_holds_month_label_and_time_but_no_phone_numbers():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    run(log)
    raw = open(log, encoding="utf-8").read()
    rows = json.loads(raw)
    assert {r["who"] for r in rows} == {"East Site", "West Site", "Yurt", "Yurt #2"}
    assert all(set(r) == {"ym", "who", "at"} for r in rows) and "+1555" not in raw


def test_logs_do_not_show_message_text_or_amounts(capsys):
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    run(log)
    out = capsys.readouterr().out
    assert "Base rent" not in out and "$" not in out
    assert "message ready" in out


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))


def test_an_only_test_send_does_not_block_the_real_send():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    test, code = run(log, "--only", "East Site")
    assert test == ["+15550000001"] and code == 0
    assert json.load(open(log))[0]["test"] is True
    real, _ = run(log)  # the scheduled run still texts everyone, East Site included
    assert len(real) == 4


def test_a_test_send_is_not_skipped_after_the_real_one():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    run(log)
    again, _ = run(log, "--only", "East Site")
    assert again == ["+15550000001"]


def _run_with_owner(log_path, *flags, fail_for=None):
    sent = []

    def fake_send(to, body):
        if fail_for and to == fail_for:
            raise RuntimeError("HTTP 400")
        sent.append((to, body))

    phones = dict(PHONES, Owner=["+15559990001", "+15559990002"])
    env = {"TENANT_PHONES": json.dumps(phones), "RENT_CONFIG": json.dumps(FAKE_RENT)}
    argv = ["send_bills", "--send", "--mode", "tenants", "--ym", YM, *flags]
    with mock.patch.object(sb, "SENT_LOG", log_path), mock.patch.object(sb, "send_sms", fake_send), \
         mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv):
        code = sb.main()
    return sent, code


def test_owners_get_a_confirmation_after_the_tenant_texts():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    sent, code = _run_with_owner(log)
    owner_texts = [b for to, b in sent if to.startswith("+1555999")]
    assert code == 0 and len(owner_texts) == 2
    assert "Sent: East Site, West Site, Yurt, Yurt #2." in owner_texts[0] and "NOT SENT" not in owner_texts[0]


def test_confirmation_names_a_failure():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    sent, code = _run_with_owner(log, fail_for="+15550000002")
    owner_texts = [b for to, b in sent if to.startswith("+1555999")]
    assert code == 1 and "NOT SENT: West Site." in owner_texts[0]


def test_no_confirmation_when_everyone_was_already_texted_or_for_a_test():
    log = os.path.join(tempfile.mkdtemp(), "sent.json")
    _run_with_owner(log)
    again, _ = _run_with_owner(log)
    assert again == []
    test, _ = _run_with_owner(os.path.join(tempfile.mkdtemp(), "sent.json"), "--only", "East Site")
    assert [to for to, _ in test] == ["+15550000001"]
