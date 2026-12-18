from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from plainlog._base import Record, RecordException
from plainlog._logger import LEVEL_DEBUG, LEVEL_ERROR, LEVEL_INFO
from plainlog._utils import get_formatted_record
from plainlog.processors import (
    AllowByName,
    AsyncBridge,
    ConsoleRenderer,
    FileWriter,
    FilterByLevel,
    FilterByName,
    FilterList,
    FingersCrossed,
    JsonFormatter,
    RedactByPattern,
    RedactFields,
    SimpleFormatter,
    Stream,
    SubProcessor,
    WhitelistLevel,
    WrapStandardHandler,
    created_datetime,
    eval_lambda,
    filter_all,
    filter_None,
    format_message,
    print_processor_error,
)
from tests.helpers import make_record, make_record_with_context

FIXED_CREATED = datetime(
    2026, 9, 20, 11, 15, 41, 123456, tzinfo=timezone.utc
).timestamp()


class BaseHandler:
    def __call__(self, record: Record) -> Any:
        return record


# ---------------------------------------------------------------------------
# Processors
# ---------------------------------------------------------------------------


class TestRedactFields:
    def test_redacts_exact_key(self) -> None:
        r = make_record(username="alice", password="hunter2")
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["password"] == "***REDACTED***"
        assert result["username"] == "alice"

    def test_case_insensitive(self) -> None:
        r = make_record(Password="hunter2")
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["Password"] == "***REDACTED***"

    def test_recurses_into_nested_dicts(self) -> None:
        r = make_record(auth={"password": "hunter2", "user": "alice"})
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["auth"]["password"] == "***REDACTED***"
        assert result["auth"]["user"] == "alice"

    def test_custom_mask(self) -> None:
        r = make_record(password="hunter2")
        redactor = RedactFields("password", mask="<hidden>")
        result = redactor(r)
        assert result["password"] == "<hidden>"

    def test_does_not_match_substring(self) -> None:
        r = make_record(user_password="hunter2")
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["user_password"] == "hunter2"

    def test_recurses_into_deeply_nested_dicts(self) -> None:
        r = make_record(a={"b": {"password": "hunter2"}})
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["a"]["b"]["password"] == "***REDACTED***"

    def test_recurses_into_lists(self) -> None:
        r = make_record(users=[{"password": "hunter2"}, {"user": "alice"}])
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["users"][0]["password"] == "***REDACTED***"
        assert result["users"][1]["user"] == "alice"

    def test_recurses_into_tuples(self) -> None:
        r = make_record(items=({"password": "hunter2"},))
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["items"][0]["password"] == "***REDACTED***"

    def test_matching_container_key_is_not_masked(self) -> None:
        r = make_record(credentials={"user": "alice"})
        redactor = RedactFields("credentials")
        result = redactor(r)
        assert result["credentials"] == {"user": "alice"}

    def test_masks_matching_leaf_inside_matching_container(self) -> None:
        r = make_record(credentials={"password": "hunter2"})
        redactor = RedactFields("credentials", "password")
        result = redactor(r)
        assert result["credentials"]["password"] == "***REDACTED***"

    def test_redacts_multiple_fields(self) -> None:
        r = make_record(password="p", token="t", user="alice")
        redactor = RedactFields("password", "token")
        result = redactor(r)
        assert result["password"] == "***REDACTED***"
        assert result["token"] == "***REDACTED***"
        assert result["user"] == "alice"

    def test_non_string_key_does_not_raise(self) -> None:
        r = make_record(password="hunter2")
        r[42] = "value"
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["password"] == "***REDACTED***"
        assert result[42] == "value"  # type: ignore

    def test_no_args_is_noop(self) -> None:
        r = make_record(password="hunter2")
        redactor = RedactFields()
        result = redactor(r)
        assert result["password"] == "hunter2"

    def test_does_not_mutate_caller_nested_dict(self) -> None:
        caller = {"password": "hunter2"}
        r = make_record(config=caller)
        redactor = RedactFields("password")
        result = redactor(r)
        assert caller == {"password": "hunter2"}
        assert result["config"]["password"] == "***REDACTED***"

    def test_leaves_record_fields_untouched(self) -> None:
        r = make_record(msg="password=hunter2", name="password")
        redactor = RedactFields("password")
        result = redactor(r)
        assert result["msg"] == "password=hunter2"
        assert result["name"] == "password"

    def test_does_not_mutate_original_record(self) -> None:
        r = make_record(password="hunter2", auth={"password": "secret"})
        result = RedactFields("password")(r)
        assert r["password"] == "hunter2"
        assert r["auth"]["password"] == "secret"
        assert result["password"] == "***REDACTED***"
        assert result["auth"]["password"] == "***REDACTED***"


class TestRedactByPattern:
    def test_redacts_matching_substring(self) -> None:
        r = make_record(user_password="hunter2", db_password="secret")
        redactor = RedactByPattern("password")
        result = redactor(r)
        assert result["user_password"] == "***REDACTED***"
        assert result["db_password"] == "***REDACTED***"

    def test_case_insensitive(self) -> None:
        r = make_record(API_KEY="abc123")
        redactor = RedactByPattern("api_key")
        result = redactor(r)
        assert result["API_KEY"] == "***REDACTED***"

    def test_recurses_into_nested_dicts(self) -> None:
        r = make_record(auth={"api_token": "abc123", "user": "alice"})
        redactor = RedactByPattern("token")
        result = redactor(r)
        assert result["auth"]["api_token"] == "***REDACTED***"
        assert result["auth"]["user"] == "alice"

    def test_leaves_non_matching_keys(self) -> None:
        r = make_record(username="alice")
        redactor = RedactByPattern("password", "token", "secret")
        result = redactor(r)
        assert result["username"] == "alice"

    def test_custom_mask(self) -> None:
        r = make_record(secret_key="abc123")
        redactor = RedactByPattern("secret", mask="<hidden>")
        result = redactor(r)
        assert result["secret_key"] == "<hidden>"

    def test_no_match_returns_equal_record(self) -> None:
        r = make_record()
        redactor = RedactByPattern("password")
        result = redactor(r)
        assert result == r

    def test_recurses_into_deeply_nested_dicts(self) -> None:
        r = make_record(a={"b": {"password": "hunter2"}})
        redactor = RedactByPattern("password")
        result = redactor(r)
        assert result["a"]["b"]["password"] == "***REDACTED***"

    def test_recurses_into_lists(self) -> None:
        r = make_record(users=[{"api_token": "t"}, {"user": "alice"}])
        redactor = RedactByPattern("token")
        result = redactor(r)
        assert result["users"][0]["api_token"] == "***REDACTED***"
        assert result["users"][1]["user"] == "alice"

    def test_recurses_into_tuples(self) -> None:
        r = make_record(items=({"api_token": "t"},))
        redactor = RedactByPattern("token")
        result = redactor(r)
        assert result["items"][0]["api_token"] == "***REDACTED***"

    def test_matching_container_key_is_not_masked(self) -> None:
        r = make_record(api_key={"value": "secret"})
        redactor = RedactByPattern("api_key")
        result = redactor(r)
        assert result["api_key"] == {"value": "secret"}

    def test_redacts_multiple_patterns(self) -> None:
        r = make_record(
            user_password="a",
            api_token="b",
            secret_key="c",
            user="d",
        )
        redactor = RedactByPattern("password", "token", "secret")
        result = redactor(r)
        assert result["user_password"] == "***REDACTED***"
        assert result["api_token"] == "***REDACTED***"
        assert result["secret_key"] == "***REDACTED***"
        assert result["user"] == "d"

    def test_non_string_key_does_not_raise(self) -> None:
        r = make_record(password="hunter2")
        r[42] = "value"
        redactor = RedactByPattern("password")
        result = redactor(r)
        assert result["password"] == "***REDACTED***"
        assert result[42] == "value"  # type: ignore

    def test_no_args_is_noop(self) -> None:
        r = make_record(password="hunter2")
        redactor = RedactByPattern()
        result = redactor(r)
        assert result["password"] == "hunter2"

    def test_does_not_mutate_caller_nested_dict(self) -> None:
        caller = {"api_token": "abc123"}
        r = make_record(config=caller)
        redactor = RedactByPattern("token")
        result = redactor(r)
        assert caller == {"api_token": "abc123"}
        assert result["config"]["api_token"] == "***REDACTED***"

    def test_recurses_into_list_inside_tuple(self) -> None:
        r = make_record(items=([{"api_token": "t"}],))
        result = RedactByPattern("token")(r)
        assert result["items"][0][0]["api_token"] == "***REDACTED***"

    def test_does_not_mutate_original_record(self) -> None:
        r = make_record(api_token="abc123", auth={"api_token": "secret"})
        result = RedactByPattern("token")(r)
        assert r["api_token"] == "abc123"
        assert r["auth"]["api_token"] == "secret"
        assert result["api_token"] == "***REDACTED***"
        assert result["auth"]["api_token"] == "***REDACTED***"


class TestFilterNone:
    def test_filters_when_name_is_none(self) -> None:
        r = make_record(name=None)
        assert filter_None(r) == {}

    def test_passes_when_name_not_none(self) -> None:
        r = make_record(name="valid")
        assert filter_None(r) is r


def test_print_processor_error_prints_and_returns_record(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r = {"processor_error_message": "boom", "processor_error_name_repr": "<proc>"}
    result = print_processor_error(r)
    output = capsys.readouterr().err
    assert result is r
    assert "Got processor <proc> error: boom." in output


def test_print_processor_error_silent_without_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    r = {}
    result = print_processor_error(r)
    assert result is r
    assert capsys.readouterr().err == ""


class TestFilterAll:
    def test_filters_all(self) -> None:
        assert filter_all(make_record()) == {}


class TestFilterByName:
    def test_filters_matching_parent(self) -> None:
        r = make_record(name="foo.bar.baz")
        filt = FilterByName("foo")
        result = filt(r)
        assert result == {}

    def test_passes_non_matching(self) -> None:
        r = make_record(name="other.module")
        filt = FilterByName("foo")
        result = filt(r)
        assert result is r

    def test_filters_when_name_is_none(self) -> None:
        r = make_record(name=None)
        filt = FilterByName("foo")
        assert filt(r) == {}


class TestAllowByName:
    def test_allows_matching_parent(self) -> None:
        r = make_record(name="foo.bar.baz")
        filt = AllowByName("foo")
        assert filt(r) is r

    def test_drops_non_matching(self) -> None:
        r = make_record(name="other.module")
        filt = AllowByName("foo")
        assert filt(r) == {}

    def test_drops_when_name_is_none(self) -> None:
        r = make_record(name=None)
        filt = AllowByName("foo")
        assert filt(r) == {}

    def test_drops_when_name_is_empty(self) -> None:
        r = make_record(name="")
        filt = AllowByName("foo")
        assert filt(r) == {}


class TestFilterByLevel:
    def test_passes_above_level(self) -> None:
        r = make_record(name="test", level=LEVEL_INFO)
        filt = FilterByLevel({"test": 10})
        result = filt(r)
        assert result is r

    def test_filters_below_level(self) -> None:
        r = make_record(name="test", level=LEVEL_DEBUG)
        filt = FilterByLevel({"test": 20})
        result = filt(r)
        assert result == {}

    def test_checks_parent_modules(self) -> None:
        r = make_record(name="a.b.c", level=LEVEL_DEBUG)
        filt = FilterByLevel({"a": 20})
        result = filt(r)
        assert result == {}

    def test_passes_if_level_is_none(self) -> None:
        r = make_record(name="unconfigured", level=LEVEL_DEBUG)
        filt = FilterByLevel({"other": 20})
        result = filt(r)
        assert result is r

    def test_filters_with_false(self) -> None:
        r = make_record(name="blocked", level=LEVEL_DEBUG)
        filt = FilterByLevel({"blocked": False})
        result = filt(r)
        assert result == {}

    def test_filters_nested_module_with_higher_parent_level(self) -> None:
        r = make_record(name="a.b.c", level=LEVEL_DEBUG)
        filt = FilterByLevel({"a": 30})
        result = filt(r)
        assert result == {}

    def test_exact_module_name(self) -> None:
        r = make_record(name="mymodule", level=LEVEL_DEBUG)
        filt = FilterByLevel({"mymodule": 5})
        result = filt(r)
        assert result is r

    def test_passes_record_with_none_name(self) -> None:
        r = make_record(name=None, level=LEVEL_DEBUG)
        filt = FilterByLevel({"a": 20})
        assert filt(r) is r

    def test_parent_level_still_applies_with_lower_child_level(self) -> None:
        r = make_record(name="parent.child", level=15)
        filt = FilterByLevel({"parent": 20, "parent.child": 10})
        assert filt(r) == {}


class TestFilterList:
    def test_blacklist_filters_out(self) -> None:
        fm = FilterList(blacklist=["secret"])
        r = make_record(name="secret.module")
        assert fm(r) == {}

    def test_whitelist_allows(self) -> None:
        fm = FilterList(blacklist=["secret"], whitelist=["allowed"])
        r = make_record(name="allowed.module")
        assert fm(r) is r

    def test_whitelist_overrides_blacklist(self) -> None:
        fm = FilterList(blacklist=["secret"], whitelist=["secret"])
        r = make_record(name="secret.module")
        assert fm(r) is r

    def test_blacklist_without_whitelist_filters(self) -> None:
        fm = FilterList(blacklist=["secret"], whitelist=["public"])
        r = make_record(name="secret.module")
        assert fm(r) == {}

    def test_no_match_passes(self) -> None:
        fm = FilterList(blacklist=["secret"])
        r = make_record(name="public.module")
        assert fm(r) is r

    def test_partition_caching(self) -> None:
        fm = FilterList(blacklist=["a"])
        p1 = fm.partition("a.b.c")
        p2 = fm.partition("a.b.c")
        assert p1 is p2
        assert fm._partition.cache_info().hits == 1
        assert fm._partition.cache_info().maxsize == 128

    def test_partition_cache_evicts_beyond_maxsize(self) -> None:
        fm = FilterList(blacklist=[])
        for i in range(129):
            fm.partition(f"name{i}")
        fm.partition("name0")
        assert fm._partition.cache_info().misses == 130

    def test_partition_cache_bound_to_instance(self) -> None:
        fm1 = FilterList(blacklist=[])
        fm2 = FilterList(blacklist=[])
        assert fm1.partition("a.b") is not fm2.partition("a.b")
        assert fm1._partition.cache_info().misses == 1
        assert fm2._partition.cache_info().misses == 1

    def test_partition(self) -> None:
        fm = FilterList(blacklist=["a"])
        parts = fm.partition("a.b.c")
        assert parts == {"a", "a.b", "a.b.c"}

    def test_whitelist_only_exempts_without_restricting(self) -> None:
        fm = FilterList(blacklist=[], whitelist=["allowed"])
        allowed = make_record(name="allowed.module")
        other = make_record(name="other")
        assert fm(allowed) is allowed
        assert fm(other) is other


class TestWhitelistLevel:
    def test_filters_non_whitelisted(self) -> None:
        wl = WhitelistLevel({"allowed": 10})
        r = make_record(name="other", level=LEVEL_DEBUG)
        assert wl(r) == {}

    def test_passes_whitelisted_at_level(self) -> None:
        wl = WhitelistLevel({"mymod": 10})
        r = make_record(name="mymod.sub", level=LEVEL_DEBUG)
        assert wl(r) is r

    def test_filters_below_whitelisted_level(self) -> None:
        wl = WhitelistLevel({"mymod": 20})
        r = make_record(name="mymod.sub", level=LEVEL_DEBUG)
        assert wl(r) == {}

    def test_partition(self) -> None:
        wl = WhitelistLevel({"a": 10})
        parts = wl.partition("a.b.c")
        assert parts == {"a", "a.b", "a.b.c"}

    def test_partition_cached(self) -> None:
        wl = WhitelistLevel({"x": 10})
        p1 = wl.partition("x.y.z")
        p2 = wl.partition("x.y.z")
        assert p1 is p2
        assert wl._partition.cache_info().hits == 1
        assert wl._partition.cache_info().maxsize == 128

    def test_partition_cache_bound_to_instance(self) -> None:
        wl1 = WhitelistLevel({"x": 10})
        wl2 = WhitelistLevel({"x": 10})
        assert wl1.partition("x.y") is not wl2.partition("x.y")
        assert wl1._partition.cache_info().misses == 1
        assert wl2._partition.cache_info().misses == 1

    def test_overlapping_entries_all_apply(self) -> None:
        wl = WhitelistLevel({"parent": 10, "parent.child": 30})
        assert wl(make_record(name="parent.child", level=20)) == {}
        assert wl(make_record(name="parent.other", level=20))["name"] == "parent.other"


class TestSubProcessor:
    def test_default_processors(self) -> None:
        sub = SubProcessor()
        assert sub._processors == ()

    def test_runs_processors_on_copy(self) -> None:
        def add_key(record: Record) -> Any:
            record["added"] = True
            return record

        sub = SubProcessor([add_key])
        r = make_record()
        result = sub(r)
        assert result is not r
        assert result["added"] is True
        assert "added" not in r

    def test_stops_when_processor_drops_record(self) -> None:
        calls = []

        def first(record: Record) -> Any:
            calls.append("first")
            return {}

        def second(record: Record) -> Any:
            calls.append("second")
            return record

        sub = SubProcessor([first, second])
        assert sub(make_record()) == {}
        assert calls == ["first"]

    def test_close_forwards_and_suppresses_errors(self) -> None:
        closed = []

        class Closer:
            def __call__(self, record: Record) -> Any:
                return record

            def close(self) -> None:
                closed.append("closer")

        class BrokenCloser:
            def __call__(self, record: Record) -> Any:
                return record

            def close(self) -> None:
                raise RuntimeError("close failed")

        sub = SubProcessor([Closer(), BrokenCloser()])
        sub.close()
        assert closed == ["closer"]

    def test_preserves_record_exception_through_copy(self) -> None:
        from sys import exc_info

        from plainlog._base import RecordException

        try:
            raise ValueError("bang")
        except ValueError:
            record = {
                "msg": "with exception",
                "message": "with exception",
                "exception": RecordException(*exc_info()),
            }

        captured = []

        def capture(record: Any) -> Any:
            captured.append(record)
            return record

        sub = SubProcessor([capture])
        result = sub(record)

        assert result is not record
        assert result["exception"].type is ValueError
        assert str(result["exception"].value) == "bang"
        assert result["exception"].traceback is not None
        assert "processor_error_message" not in result
        assert "processor_error_name_repr" not in result
        assert captured

    def test_chains_processors_in_order(self) -> None:
        seen = []

        def first(record: Record) -> Any:
            seen.append(("first", record.get("step")))
            record["step"] = 1
            return record

        def second(record: Record) -> Any:
            seen.append(("second", record.get("step")))
            record["step"] = 2
            return record

        result = SubProcessor([first, second])(make_record())
        assert seen == [("first", None), ("second", 1)]
        assert result["step"] == 2

    def test_close_tolerates_processor_without_close(self) -> None:
        SubProcessor([lambda record: record]).close()

    def test_copy_is_shallow(self) -> None:
        nested = {"value": 1}
        original = make_record(nested=nested)

        def mutate(record: Record) -> Any:
            record["nested"]["value"] = 2
            return record

        result = SubProcessor([mutate])(original)
        assert result is not original
        assert original["nested"]["value"] == 2


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------


def test_created_datetime_sets_utc_datetime() -> None:
    record = make_record(created=FIXED_CREATED)

    result = created_datetime(record)

    assert result is record
    assert result["created_datetime"] == datetime.fromtimestamp(
        FIXED_CREATED, tz=timezone.utc
    )


def test_created_datetime_keeps_existing_value() -> None:
    value = datetime.fromtimestamp(FIXED_CREATED, tz=timezone.utc)
    record = make_record(created=FIXED_CREATED, created_datetime=value)

    result = created_datetime(record)

    assert result is record
    assert result["created_datetime"] is value


class TestFormatMessage:
    def test_format_message_simple(self) -> None:
        message = "my message"
        log_record = make_record_with_context(message)
        result = format_message(log_record)
        assert result is log_record
        assert result["message"] == message

    def test_format_message_uses_record_keys(self) -> None:
        log_record = make_record_with_context("my message {user}", user="one")
        result = format_message(log_record)
        assert result["message"] == "my message one"

    def test_format_message_can_use_core_keys(self) -> None:
        log_record = make_record_with_context("logger {name}")
        result = format_message(log_record)
        assert result["message"] == "logger root"

    def test_format_message_keeps_existing(self) -> None:
        log_record = make_record_with_context("ignored {user}", user="x")
        log_record["message"] = "already formatted"
        result = format_message(log_record)
        assert result["message"] == "already formatted"

    def test_format_message_non_string_msg(self) -> None:
        log_record = make_record_with_context(msg={"a": 1})
        assert format_message(log_record)["message"] == "{'a': 1}"

    def test_format_message_literal_braces_fallback(self) -> None:
        log_record = make_record_with_context("literal {} braces")
        assert format_message(log_record)["message"] == "literal {} braces"

    def test_format_message_missing_placeholder_fallback(self) -> None:
        log_record = make_record_with_context("hello {missing}")
        assert format_message(log_record)["message"] == "hello {missing}"

    def test_format_message_missing_msg_uses_empty_string(self) -> None:
        log_record = make_record_with_context("unused")
        del log_record["msg"]
        assert format_message(log_record)["message"] == ""

    def test_format_message_interpolates_template(self) -> None:
        templatelib = pytest.importorskip("string.templatelib")
        template = templatelib.Template(
            "hello ",
            templatelib.Interpolation("world", "name", "r", ""),
            " ",
            templatelib.Interpolation(3, "n", None, ">3"),
        )
        log_record = make_record_with_context(template)
        result = format_message(log_record)
        assert result["message"] == "hello 'world'   3"
        assert result["msg"] is template

    def test_format_message_works_with_simple_formatter(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("hello")
        log_record["created_datetime"] = datetime.fromtimestamp(
            FIXED_CREATED, tz=timezone.utc
        )
        result = sf(format_message(log_record))
        assert result["formatted_record"].endswith("hello")


def test_get_formatted_record_prefers_formatted_record() -> None:
    record = make_record(msg="raw", message="pretty", formatted_record="final")
    assert get_formatted_record(record) == "final"


def test_get_formatted_record_falls_back_to_message() -> None:
    record = make_record(msg="raw", message="pretty")
    assert get_formatted_record(record) == "pretty"


def test_get_formatted_record_falls_back_to_msg() -> None:
    record = make_record(msg={"a": 1})
    assert get_formatted_record(record) == "{'a': 1}"


def test_get_formatted_record_coerces_non_string() -> None:
    record = make_record(msg="raw", formatted_record=123)
    assert get_formatted_record(record) == "123"


def test_get_formatted_record_missing_msg_raises_key_error() -> None:
    with pytest.raises(KeyError):
        get_formatted_record({})


def test_eval_lambda_in_place() -> None:
    record = {"data": lambda: "result"}

    res = eval_lambda(record)

    assert res is record
    assert record["data"] == "result"


def test_eval_lambda_leaves_non_lambda_unchanged() -> None:
    def myfunc() -> Any:
        return "result"

    record = {"func": myfunc, "value": 1}

    eval_lambda(record)

    assert record["func"] is myfunc
    assert record["value"] == 1


def test_eval_lambda_suppresses_errors() -> None:
    def boom() -> Any:
        raise ValueError

    record = {"bad": lambda: boom(), "ok": lambda: "result"}

    eval_lambda(record)

    assert callable(record["bad"])
    assert record["ok"] == "result"


class TestSimpleFormatter:
    def test_call(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("my message")
        result = sf(log_record)
        assert result is log_record
        assert "DEBUG    [root] my message" in result["formatted_record"]

    def test_full_utc_timestamp_without_offset(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("my message")
        log_record["created"] = FIXED_CREATED
        result = sf(log_record)

        assert result["formatted_record"].startswith("2026-09-20 11:15:41.123456 ")
        assert "+00:00" not in result["formatted_record"]

    def test_user_key_not_appended_by_default(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("my message", user="alice")
        result = sf(log_record)

        assert result["formatted_record"].endswith("my message")
        assert "alice" not in result["formatted_record"]

    def test_no_trailing_space(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("my message")
        result = sf(log_record)

        assert result["formatted_record"].endswith("my message")

    def test_custom_format(self) -> None:
        sf = SimpleFormatter("{level_name}: {message}")
        result = sf(make_record_with_context("my message"))

        assert result["formatted_record"] == "DEBUG: my message"

    def test_custom_format_without_user_key(self) -> None:
        sf = SimpleFormatter("{message}")
        result = sf(make_record_with_context("my message"))

        assert result["formatted_record"] == "my message"

    def test_custom_format_includes_user_key(self) -> None:
        sf = SimpleFormatter("{message} {k}")
        result = sf(make_record_with_context("my message", k="v"))

        assert result["formatted_record"] == "my message v"

    def test_interpolates_msg_from_record(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("hello {user}", user="bob")
        result = sf(log_record)

        assert "hello bob" in result["formatted_record"]

    def test_does_not_append_traceback(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("boom")
        try:
            raise ValueError("bad")
        except ValueError:
            log_record["exception"] = RecordException(*sys.exc_info())

        out = sf(log_record)["formatted_record"]

        assert out.endswith("boom")
        assert "Traceback (most recent call last):" not in out
        assert "ValueError: bad" not in out

    def test_does_not_append_empty_exception(self) -> None:
        sf = SimpleFormatter()
        log_record = make_record_with_context("boom")
        log_record["exception"] = RecordException(None, None, None)

        out = sf(log_record)["formatted_record"]

        assert out.endswith("boom")
        assert "NoneType: None" not in out

    def test_non_string_msg(self) -> None:
        sf = SimpleFormatter("{message}")
        result = sf(make_record_with_context(msg=123))
        assert result["formatted_record"] == "123"

    def test_unknown_format_placeholder_raises_key_error(self) -> None:
        sf = SimpleFormatter("{unknown}")
        with pytest.raises(KeyError):
            sf(make_record_with_context("boom"))


class TestJsonFormatter:
    def test_call(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("my message")
        result = f(record)
        json_result = json.loads(result["formatted_record"])

        serializable = {
            "message": "my message",
            "name": record["name"],
            "created": record["created"],
            "level_name": record["level_name"],
            "level_no": record["level"],
            "process_id": record["process_id"],
            "process_name": record["process_name"],
        }

        assert json_result == serializable
        assert "extra" not in json_result

    def test_custom_converter(self) -> None:
        f = JsonFormatter(converter=lambda x: "CUSTOM")
        record = make_record_with_context("test")
        record["function"] = object()
        result = json.loads(f(record)["formatted_record"])
        assert result["function"] == "CUSTOM"

    def test_exclude_keys_removes_extra_and_fixed_keys(self) -> None:
        f = JsonFormatter(exclude_keys=("secret", "name"))
        record = make_record_with_context("test")
        record["custom_key"] = "val"
        record["secret"] = "hidden"
        result = json.loads(f(record)["formatted_record"])
        assert result["custom_key"] == "val"
        assert "secret" not in result
        assert "name" not in result

    def test_includes_user_fields_automatically(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("test")
        record["user"] = "alice"
        record["request"] = {"id": 7}
        result = json.loads(f(record)["formatted_record"])
        assert result["user"] == "alice"
        assert result["request"] == {"id": 7}

    def test_skips_unserializable_values(self) -> None:
        f = JsonFormatter()
        circular: list[Any] = []
        circular.append(circular)
        record = make_record_with_context("test")
        record["circular"] = circular
        record["good"] = "ok"
        result = json.loads(f(record)["formatted_record"])
        assert "circular" not in result
        assert result["good"] == "ok"

    def test_exception_includes_traceback_text(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("boom")
        try:
            raise ValueError("bad")
        except ValueError:
            record["exception"] = RecordException(*sys.exc_info())

        exception = json.loads(f(record)["formatted_record"])["exception"]

        assert exception["traceback"] is True
        assert exception["traceback_text"].startswith(
            "Traceback (most recent call last):"
        )
        assert "ValueError: bad" in exception["traceback_text"]

    def test_exception_without_traceback_has_null_text(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("boom")
        record["exception"] = RecordException(ValueError, ValueError("bad"), None)

        exception = json.loads(f(record)["formatted_record"])["exception"]

        assert exception["traceback"] is False
        assert exception["traceback_text"] is None

    def test_indent_separators_sort_keys(self) -> None:
        f = JsonFormatter(
            indent=2,
            separators=(",", ": "),
            sort_keys=True,
        )
        record = make_record_with_context("test", z_key="z", a_key="a")
        out = f(record)["formatted_record"]
        assert "\n" in out
        assert out.index('"a_key"') < out.index('"z_key"')

    def test_default_includes_caller_fields_and_none_values(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("test")
        record["file_name"] = "app.py"
        record["line"] = 3
        record["module"] = None
        result = json.loads(f(record)["formatted_record"])
        assert result["file_name"] == "app.py"
        assert result["line"] == 3
        assert result["module"] is None

    def test_default_converter_stringifies_values(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("test")
        record["obj"] = object()
        result = json.loads(f(record)["formatted_record"])
        assert isinstance(result["obj"], str)

    def test_exception_with_all_none_fields(self) -> None:
        f = JsonFormatter()
        record = make_record_with_context("boom")
        record["exception"] = RecordException(None, None, None)
        result = json.loads(f(record)["formatted_record"])
        assert result["exception"] == {
            "type": None,
            "value": None,
            "traceback": False,
            "traceback_text": None,
        }


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


class TestStream:
    def test_init_default_stream(self) -> None:
        h = Stream()
        assert h._stream is sys.stderr

    def test_init_with_stream(self) -> None:
        buf = io.StringIO()
        h = Stream(stream=buf)
        assert h._stream is buf

    def test_repr(self) -> None:
        h = Stream()
        assert "Stream" in repr(h)

    def test_call_writes_to_stream(self) -> None:
        buf = io.StringIO()
        h = Stream(stream=buf)
        record = make_record_with_context("hello")
        h(record)
        assert "hello" in buf.getvalue()

    def test_write_flushable(self) -> None:
        buf = io.StringIO()
        h = Stream(stream=buf)
        h.write("test")
        assert buf.getvalue() == "test\n"

    def test_write_non_flushable(self) -> None:
        class NoFlush:
            def write(self, msg: Any) -> None:
                self._written = msg

        stream = NoFlush()
        h = Stream(stream=stream)  # type: ignore
        h.write("test")
        assert stream._written == "test\n"

    def test_write_calls_flush(self) -> None:
        class FlushTracking:
            def __init__(self) -> None:
                self.flushed = 0
                self.written = ""

            def write(self, msg: str) -> None:
                self.written += msg

            def flush(self) -> None:
                self.flushed += 1

        stream = FlushTracking()
        h = Stream(stream=stream)  # type: ignore
        h.write("test")
        assert stream.written == "test\n"
        assert stream.flushed == 1

    def test_close(self) -> None:
        Stream(sys.stderr).close()

    def test_custom_terminator(self) -> None:
        buf = io.StringIO()
        h = Stream(stream=buf)
        h.terminator = "---\n"
        h.write("hello")
        assert buf.getvalue() == "hello---\n"

    def test_call_returns_record(self) -> None:
        h = Stream()
        record = make_record_with_context()
        assert h(record) is record


class TestWrapStandardHandler:
    def test_init_and_repr(self) -> None:
        std = logging.StreamHandler(sys.stdout)
        h = WrapStandardHandler(std)
        assert "WrapStandardHandler" in repr(h)
        assert "StreamHandler" in repr(h)

    def test_call_returns_record(self) -> None:
        std = logging.StreamHandler(sys.stdout)
        h = WrapStandardHandler(std)
        record = make_record_with_context("wrapped")
        record["file_path"] = __file__
        record["line"] = 1
        record["function"] = "test_func"
        result = h(record)
        assert result is record

    def test_close(self) -> None:
        std = logging.StreamHandler(sys.stdout)
        h = WrapStandardHandler(std)
        h.close()

    def test_uses_file_path_from_caller_info(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello")
        record["file_path"] = "/tmp/example.py"
        record["line"] = 42
        record["function"] = "do_thing"

        h(record)

        lrecord = records[0]
        assert lrecord.pathname == "/tmp/example.py"
        assert lrecord.lineno == 42
        assert lrecord.funcName == "do_thing"

    def test_falls_back_to_path_key(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello")
        record["path"] = Path("/tmp/example.py")

        h(record)

        assert records[0].pathname == str(record["path"])

    def test_missing_created_keeps_factory_timestamp(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello")
        del record["created"]

        h(record)

        assert records[0].created > 0

    def test_forwards_origin_metadata(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello")
        record.update(
            process_id=12345,
            process_name="orig-process",
            thread_id=999,
            thread_name="orig-thread",
            created=1000000.0,
        )

        h(record)

        lrecord = records[0]
        assert lrecord.process == 12345
        assert lrecord.processName == "orig-process"
        assert lrecord.thread == 999
        assert lrecord.threadName == "orig-thread"
        assert lrecord.created == 1000000.0
        assert lrecord.msecs == 0.0

    def test_call_with_exception(self) -> None:
        buf = io.StringIO()
        std = logging.StreamHandler(buf)
        std.setFormatter(logging.Formatter("%(message)s"))
        h = WrapStandardHandler(std)
        record = make_record_with_context("exc")
        record["file_path"] = __file__
        record["line"] = 2
        record["function"] = "exc_test"
        try:
            raise ValueError("boom")
        except ValueError:
            exc_info = sys.exc_info()
            record["exception"] = RecordException(*exc_info)

        h(record)

        output = buf.getvalue()
        assert "Traceback (most recent call last)" in output
        assert "ValueError: boom" in output
        assert "Logging error" not in output

    def test_does_not_duplicate_rendered_traceback(self) -> None:
        buf = io.StringIO()
        std = logging.StreamHandler(buf)
        std.setFormatter(logging.Formatter("%(message)s"))
        h = WrapStandardHandler(std)
        record = make_record_with_context("boom")
        try:
            raise ValueError("bad")
        except ValueError:
            record["exception"] = RecordException(*sys.exc_info())
        record = ConsoleRenderer(colors=False)(record)

        h(record)

        output = buf.getvalue()
        assert output.count("Traceback (most recent call last)") == 1
        assert "ValueError: bad" in output

    def test_forwards_fractional_created_msecs(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello")
        record["created"] = 1000000.25
        h(record)
        assert records[0].created == 1000000.25
        assert records[0].msecs == pytest.approx(250.0)

    def test_forwards_level_name(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        record = make_record_with_context("hello", level=LEVEL_ERROR)
        h(record)
        assert records[0].levelno == LEVEL_ERROR
        assert records[0].levelname == "ERROR"

    def test_missing_line_and_function_default_to_empty(self) -> None:
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = WrapStandardHandler(Capture())
        h(make_record_with_context("hello"))
        assert records[0].lineno == 0
        assert records[0].funcName == ""

    def test_uses_custom_factory(self) -> None:
        calls = []

        def factory(*args: Any) -> logging.LogRecord:
            calls.append(args)
            return logging.LogRecord(*args)

        class CustomWrap(WrapStandardHandler):
            pass

        CustomWrap.factory = staticmethod(factory)  # type: ignore[assignment]
        records: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        h = CustomWrap(Capture())
        h(make_record_with_context("hello"))
        assert calls
        assert len(records) == 1

    def test_close_delegates_to_handler(self) -> None:
        closed = []

        class CloseTracking(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                pass

            def close(self) -> None:
                closed.append(True)
                super().close()

        h = WrapStandardHandler(CloseTracking())
        h.close()
        assert closed == [True]


class TestFingersCrossed:
    def test_init_defaults(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub)
        assert h._level == 40
        assert h._action_triggered is False

    def test_buffers_below_action_level(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub, action_level=40, buffer_size=10)
        record = make_record_with_context("low", LEVEL_DEBUG)
        record["level"] = 10
        h(record)
        assert len(h.buffered_records) == 1
        assert h._action_triggered is False

    def test_triggers_rollover_at_action_level(self) -> None:
        results = []

        class Spy(BaseHandler):
            def __call__(self, record: Record) -> Any:
                results.append(record["msg"])
                return record

        h = FingersCrossed(Spy(), action_level=40, buffer_size=10)
        debug = make_record_with_context("debug", LEVEL_DEBUG)
        debug["level"] = 10
        h(debug)

        error = make_record_with_context("error", LEVEL_ERROR)
        error["level"] = 40
        h(error)

        assert results == ["debug", "error"]
        assert h._action_triggered is True

    def test_direct_after_trigger(self) -> None:
        results = []

        class Spy(BaseHandler):
            def __call__(self, record: Record) -> Any:
                results.append(record["msg"])
                return record

        h = FingersCrossed(Spy(), action_level=40, buffer_size=10)
        d1 = make_record_with_context("first", LEVEL_DEBUG)
        d1["level"] = 10
        h(d1)

        tr = make_record_with_context("trigger", LEVEL_ERROR)
        tr["level"] = 40
        h(tr)

        aft = make_record_with_context("after", LEVEL_DEBUG)
        aft["level"] = 10
        h(aft)

        assert results == ["first", "trigger", "after"]

    def test_repr(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub, action_level=40)
        assert "FingersCrossed" in repr(h)

    def test_close(self) -> None:
        sub = BaseHandler()
        FingersCrossed(sub).close()

    def test_call_returns_record(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub)
        record = make_record_with_context()
        assert h(record) is record

    def test_rollover_empty(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub)
        h.rollover()

    def test_reset(self) -> None:
        results = []

        class Spy(BaseHandler):
            def __call__(self, record: Record) -> Any:
                results.append(record["msg"])
                return record

        h = FingersCrossed(Spy(), action_level=40, reset=True, buffer_size=10)
        d1 = make_record_with_context("d1", LEVEL_DEBUG)
        d1["level"] = 10
        h(d1)

        tr = make_record_with_context("trigger", LEVEL_ERROR)
        tr["level"] = 40
        h(tr)

        assert results == ["d1", "trigger"]

        d2 = make_record_with_context("d2", LEVEL_DEBUG)
        d2["level"] = 10
        h(d2)

        assert results == ["d1", "trigger"]
        assert h._action_triggered is False

    def test_enqueue_after_trigger(self) -> None:
        sub = BaseHandler()
        h = FingersCrossed(sub, action_level=40)
        h._action_triggered = True
        record = make_record_with_context("post", LEVEL_DEBUG)
        record["level"] = 10
        result = h.enqueue(record)
        assert result is False

    def test_buffer_size_evicts_oldest(self) -> None:
        results = []

        class Spy(BaseHandler):
            def __call__(self, record: Record) -> Any:
                results.append(record["msg"])
                return record

        h = FingersCrossed(Spy(), action_level=40, buffer_size=2)
        for msg in ("d1", "d2", "d3"):
            rec = make_record_with_context(msg, LEVEL_DEBUG)
            rec["level"] = 10
            h(rec)
        error = make_record_with_context("err", LEVEL_ERROR)
        error["level"] = 40
        h(error)
        # The triggering record is appended to the buffer too, so it evicts
        # the oldest buffered record ("d2") before the rollover flushes.
        assert results == ["d3", "err"]

    def test_action_level_accepts_string(self) -> None:
        h = FingersCrossed(BaseHandler(), action_level="ERROR")
        assert h._level == LEVEL_ERROR

    def test_close_closes_wrapped_processor(self) -> None:
        closed = []

        class Closer(BaseHandler):
            def close(self) -> None:
                closed.append(True)

        FingersCrossed(Closer()).close()
        assert closed == [True]


class TestFileWriter:
    def test_write_to_file(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path)
            record = make_record_with_context("file test")
            h(record)
            content = Path(path).read_text(encoding="utf8")
            assert "file test" in content
            h.close()
        finally:
            Path(path).unlink(missing_ok=True)

    def test_delay_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "delayed.log"
            h = FileWriter(str(path), delay=True)
            assert not path.exists()
            h(make_record_with_context("now"))
            content = path.read_text(encoding="utf8")
            assert "now" in content
            h.close()

    def test_close_reopens_if_watch(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path, watch=True, delay=True)
            h(make_record_with_context("open"))
            assert Path(path).exists()
            h.close()
            assert h._file is None
        finally:
            Path(path).unlink(missing_ok=True)

    def test_reopen_if_needed(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path, watch=False)
            h._reopen_if_needed()
            h.close()
        finally:
            Path(path).unlink(missing_ok=True)

    def test_write_recreates_if_closed(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path)
            h.close()
            assert h._file is None
            h.write("after close")
            assert h._file is not None
            h.close()
        finally:
            Path(path).unlink(missing_ok=True)

    def test_call_returns_record(self) -> None:
        h = FileWriter("/tmp/nonexistent/test.log", delay=True)
        record = make_record_with_context()
        assert h(record) is record

    def test_creates_nested_directories(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "deep" / "app.log"
        h = FileWriter(path, delay=True)
        h.write("hello")
        h.close()
        assert path.read_text(encoding="utf8") == "hello\n"

    def test_custom_terminator(self, tmp_path: Path) -> None:
        path = tmp_path / "app.log"
        h = FileWriter(path, delay=True)
        h.terminator = "---\n"
        h.write("hello")
        h.close()
        assert path.read_text(encoding="utf8") == "hello---\n"

    def test_respects_mode_and_encoding(self, tmp_path: Path) -> None:
        path = tmp_path / "app.log"
        path.write_text("old", encoding="utf8")
        h = FileWriter(path, delay=True, mode="w", encoding="utf-16")
        h.write("héllo")
        h.close()
        assert path.read_text(encoding="utf-16") == "héllo\n"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Windows cannot rename an open file"
    )
    def test_watch_reopens_after_rotation(self, tmp_path: Path) -> None:
        path = tmp_path / "app.log"
        rotated = tmp_path / "app.log.1"
        h = FileWriter(path, watch=True)
        try:
            h(make_record_with_context("first"))
            path.rename(rotated)
            h(make_record_with_context("second"))
        finally:
            h.close()
        assert "second" in path.read_text(encoding="utf8")
        assert "first" not in path.read_text(encoding="utf8")
        assert "first" in rotated.read_text(encoding="utf8")


class TestFileWriterEdgeCases:
    def test_close_twice(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path)
            h.close()
            h.close()
        finally:
            Path(path).unlink(missing_ok=True)

    def test_reopen_after_close(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".log", delete=False) as f:
            path = f.name
        try:
            h = FileWriter(path)
            h.close()
            h._reopen_if_needed()
        finally:
            Path(path).unlink(missing_ok=True)

    def test_reopen_if_needed_recreates_deleted_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.log"
            missing = Path(tmp) / "missing.log"
            h = FileWriter(str(real))
            try:
                assert real.exists()
                h._path = missing
                h._reopen_if_needed()
                assert h._file is not None
                assert missing.exists()
            finally:
                h.close()


class TestAsyncBridge:
    def test_init_and_repr(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            h = AsyncBridge(loop=loop)
            assert "AsyncBridge" in repr(h)
        finally:
            loop.close()

    def test_call_returns_record(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            h = AsyncBridge(loop=loop)
            record = make_record_with_context()
            assert h(record) is record
        finally:
            loop.close()

    def test_call_skips_when_loop_not_running(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            h = AsyncBridge(loop=loop)
            record = make_record_with_context()
            result = h(record)
            assert result is record
        finally:
            loop.close()

    def test_call_with_running_loop(self) -> None:
        async def run() -> None:
            h = AsyncBridge()
            assert h.loop is asyncio.get_running_loop()
            record = make_record_with_context("async")
            result = h(record)
            assert result is record
            assert len(h._futures) == 1

        asyncio.run(run())

    def test_close_with_pending_future(self) -> None:
        from concurrent.futures import Future

        loop = asyncio.new_event_loop()
        try:
            h = AsyncBridge(loop=loop)
            f: Future = Future()
            f.set_result(None)
            h._futures.add(f)
            h.close()
        finally:
            loop.close()

    def test_close_no_future(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            h = AsyncBridge(loop=loop)
            h.close()
        finally:
            loop.close()

    def test_init_no_loop_no_crash(self) -> None:
        # Constructing without a running loop must not raise.
        handler = AsyncBridge()
        assert handler.loop is None

    def test_call_no_loop_skips(self) -> None:
        handler = AsyncBridge()
        record = make_record_with_context()
        result = handler(record)
        assert result is record
        assert handler._futures == set()

    def test_close_flushes_all_futures(self) -> None:
        collected = []

        class CollectingAsyncBridge(AsyncBridge):
            async def write(self, message: Any) -> None:
                collected.append(message)

        loop = asyncio.new_event_loop()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        for _ in range(100):
            if loop.is_running():
                break
            time.sleep(0.001)
        try:
            handler = CollectingAsyncBridge(loop=loop)
            for i in range(5):
                handler(make_record_with_context(f"msg-{i}"))
            handler.close()
            assert len(collected) == 5
            for i in range(5):
                assert any(f"msg-{i}" in c for c in collected)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2)
            loop.close()

    def test_close_with_cancelled_future(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            handler = AsyncBridge(loop=loop)
            future = loop.create_future()
            future.cancel()
            handler._futures.add(future)
            handler.close()
        finally:
            loop.close()

    def test_close_ignores_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from concurrent.futures import Future

        from plainlog import _env

        monkeypatch.setattr(_env, "DEFAULT_WAIT_TIMEOUT", 0.01)
        loop = asyncio.new_event_loop()
        try:
            handler = AsyncBridge(loop=loop)
            handler._futures.add(Future())
            handler.close()
            assert handler._futures == set()
        finally:
            loop.close()

    def test_close_propagates_write_error(self) -> None:
        from concurrent.futures import Future

        loop = asyncio.new_event_loop()
        try:
            handler = AsyncBridge(loop=loop)
            future: Future = Future()
            future.set_exception(ValueError("boom"))
            handler._futures.add(future)
            with pytest.raises(ValueError, match="boom"):
                handler.close()
        finally:
            loop.close()

    def test_call_with_done_future(self) -> None:
        collected = []

        class CollectingAsyncBridge(AsyncBridge):
            async def write(self, message: Any) -> None:
                collected.append(message)

        loop = asyncio.new_event_loop()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        for _ in range(100):
            if loop.is_running():
                break
            time.sleep(0.001)
        try:
            handler = CollectingAsyncBridge(loop=loop)
            handler(make_record_with_context("first"))
            # Wait until the first write's future has completed.
            for _ in range(100):
                if any(f.done() for f in handler._futures):
                    break
                time.sleep(0.001)
            # A second call while a done future exists must prune it.
            handler(make_record_with_context("second"))
            assert len(handler._futures) == 1
            handler.close()
            assert len(collected) == 2
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2)
            loop.close()

    def test_call_appends_terminator(self) -> None:
        collected = []

        class CollectingAsyncBridge(AsyncBridge):
            async def write(self, message: Any) -> None:
                collected.append(message)

        loop = asyncio.new_event_loop()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        t = threading.Thread(target=run_loop, daemon=True)
        t.start()
        for _ in range(100):
            if loop.is_running():
                break
            time.sleep(0.001)
        try:
            handler = CollectingAsyncBridge(loop=loop)
            handler(make_record_with_context("first"))
            handler.close()
            assert collected == ["first\n"]
        finally:
            loop.call_soon_threadsafe(loop.stop)
            t.join(timeout=2)
            loop.close()

    def test_call_loop_raises_runtimeerror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FakeLoop:
            def is_running(self) -> Any:
                return True

        class PlainAsyncBridge(AsyncBridge):
            def write(self, message: Any) -> Any:
                return None

        handler = PlainAsyncBridge(loop=FakeLoop())  # type: ignore
        monkeypatch.setattr(
            asyncio,
            "run_coroutine_threadsafe",
            lambda coro, loop: (_ for _ in ()).throw(RuntimeError("loop not running")),
        )
        record = make_record_with_context()
        result = handler(record)
        assert result is record
        assert handler._futures == set()
