"""Security, encryption, cookie parsing, and thread ID / URL extraction tests."""

from __future__ import annotations

import pytest

from services.security import (
    SecurityError,
    SessionCipher,
    extract_thread_id_from_input,
    parse_session_input,
    redact_secrets,
    validate_group_title,
    validate_message_text,
    validate_thread_id,
    validate_username,
)


def test_session_cipher_roundtrip():
    cipher = SessionCipher(fallback_secret="strong-test-secret")
    token = cipher.encrypt_json({"sessionid": "123:abc:1", "nested": {"x": 42}})
    assert "abc" not in token
    assert cipher.decrypt_json(token) == {"sessionid": "123:abc:1", "nested": {"x": 42}}

    wrong = SessionCipher(fallback_secret="different-secret")
    with pytest.raises(SecurityError):
        wrong.decrypt_json(token)


def test_parse_session_input_formats():
    raw = parse_session_input("123456%3Aabcdef_token_xyz%3A2")
    assert raw["sessionid"] == "123456:abcdef_token_xyz:2"
    assert raw["ds_user_id"] == "123456"

    hdr = parse_session_input("csrftoken=csrf123; sessionid=999%3Axyz_tok_12345%3A1; ds_user_id=999")
    assert hdr["sessionid"] == "999:xyz_tok_12345:1"
    assert hdr["csrftoken"] == "csrf123"

    js = parse_session_input('{"sessionid":"555:json_tok_98765:1","csrftoken":"c1"}')
    assert js["sessionid"] == "555:json_tok_98765:1"

    with pytest.raises(ValueError):
        parse_session_input("short")


def test_thread_id_and_direct_url_validation():
    tid38 = "34028236684171030094912812345678901234"
    assert len(tid38) == 38
    assert validate_thread_id(tid38) == tid38

    url = f"https://www.instagram.com/direct/t/{tid38}/"
    assert extract_thread_id_from_input(url) == tid38
    assert validate_thread_id(url) == tid38

    with pytest.raises(ValueError):
        validate_thread_id("group_name_not_id")
    with pytest.raises(ValueError):
        validate_thread_id("1234")


def test_redact_secrets_and_validators():
    msg = "Error sessionid=abc123secret; csrftoken=tok999; password=myPass! ds_user_id=98765"
    red = redact_secrets(msg)
    assert "abc123secret" not in red
    assert "tok999" not in red
    assert "myPass!" not in red
    assert "98765" not in red

    assert validate_username("@Test_User.1") == "test_user.1"
    assert validate_group_title("  My Group  ") == "My Group"
    assert validate_message_text("  Hello  ") == "Hello"
