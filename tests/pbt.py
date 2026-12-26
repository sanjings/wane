#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-dependency property-based testing, shrinking, and exhaustive FSM verifier."""

import itertools
import math
import random


class PropertyFailure(AssertionError):
    """Raised when a property or exhaustive model check finds a counterexample."""


def _gen(fn, check=None):
    fn._valid = check
    return fn


class Gen:
    """Deterministic value generators backed by random.Random."""

    @staticmethod
    def ints(lo, hi):
        return _gen(lambda rng: rng.randint(lo, hi), lambda v: isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi)

    @staticmethod
    def floats(lo=-1e6, hi=1e6, specials=False):
        def gen(rng):
            if specials and rng.random() < 0.2:
                return rng.choice([0.0, -0.0, float("nan"), float("inf"), float("-inf"), -1.0, 100.0])
            return rng.uniform(lo, hi)
        check = None if specials else (lambda v: isinstance(v, (int, float)) and math.isfinite(v) and lo <= v <= hi)
        return _gen(gen, check)

    @staticmethod
    def bools():
        return _gen(lambda rng: rng.choice([False, True]), lambda v: isinstance(v, bool))

    @staticmethod
    def one_of(choices):
        seq = tuple(choices)
        return _gen(lambda rng: rng.choice(seq), lambda v: v in seq)

    @staticmethod
    def optional(inner, none_prob=0.25):
        inner_ok = getattr(inner, "_valid", None)
        check = (lambda v: v is None or (inner_ok(v) if inner_ok else True))
        return _gen(lambda rng: None if rng.random() < none_prob else inner(rng), check)

    @staticmethod
    def text(alphabet, min_len=0, max_len=24):
        allowed = set(alphabet)
        return _gen(
            lambda rng: "".join(rng.choice(alphabet) for _ in range(rng.randint(min_len, max_len))),
            lambda v: isinstance(v, str) and min_len <= len(v) <= max_len and all(c in allowed for c in v),
        )

    @staticmethod
    def lists(elem_gen, min_len=0, max_len=12):
        elem_ok = getattr(elem_gen, "_valid", None)
        return _gen(
            lambda rng: [elem_gen(rng) for _ in range(rng.randint(min_len, max_len))],
            lambda v: isinstance(v, list) and min_len <= len(v) <= max_len and (all(elem_ok(x) for x in v) if elem_ok else True),
        )

    @staticmethod
    def dicts(key_gen, val_gen, min_len=0, max_len=8):
        return _gen(lambda rng: {key_gen(rng): val_gen(rng) for _ in range(rng.randint(min_len, max_len))})


def _shrink_value(value):
    """Yield simpler candidates for automatic counterexample minimization."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        if value != 0:
            yield 0
            if value < 0:
                yield -value
            step = value // 2
            while step != 0 and step != value:
                yield step
                step //= 2
    elif isinstance(value, float):
        if math.isfinite(value) and value != 0.0:
            yield 0.0
            rounded = float(int(value))
            if rounded != value:
                yield rounded
    elif isinstance(value, str):
        if value:
            yield ""
            if len(value) > 1:
                mid = len(value) // 2
                yield value[:mid]
                yield value[mid:]
                for i in range(len(value)):
                    yield value[:i] + value[i + 1:]
    elif isinstance(value, list):
        if value:
            yield []
            if len(value) > 1:
                mid = len(value) // 2
                yield value[:mid]
                yield value[mid:]
            for i in range(len(value)):
                yield value[:i] + value[i + 1:]
            for i, item in enumerate(value):
                for simpler in _shrink_value(item):
                    nxt = list(value)
                    nxt[i] = simpler
                    yield nxt
    elif isinstance(value, tuple):
        for i, item in enumerate(value):
            for simpler in _shrink_value(item):
                nxt = list(value)
                nxt[i] = simpler
                yield tuple(nxt)
    elif isinstance(value, dict):
        keys = list(value.keys())
        if keys:
            yield {}
            for k in keys:
                nxt = dict(value)
                nxt.pop(k)
                yield nxt
            for k in keys:
                for simpler in _shrink_value(value[k]):
                    nxt = dict(value)
                    nxt[k] = simpler
                    yield nxt


def _shrink_args(args, fails, budget=120):
    best = args
    steps = 0
    improved = True
    while improved and steps < budget:
        improved = False
        for candidate in _shrink_value(best):
            steps += 1
            if steps > budget:
                break
            if fails(candidate):
                best = candidate
                improved = True
                break
    return best


def forall(name, *generators, trials=200, seed=20261226):
    """Run property check across deterministic generated inputs and shrink failures."""
    def decorator(prop):
        rng = random.Random(seed)

        validators = [getattr(g, "_valid", None) for g in generators]

        def fails(args):
            if any(v is not None and not v(a) for v, a in zip(validators, args)):
                return False
            try:
                result = prop(*args)
                return result is False
            except Exception:
                return True

        for trial in range(trials):
            args = tuple(g(rng) for g in generators)
            try:
                result = prop(*args)
                if result is False:
                    raise AssertionError("property returned False")
            except Exception as exc:
                minimal = _shrink_args(args, fails)
                try:
                    prop(*minimal)
                    err = exc
                except Exception as shrunk_exc:
                    err = shrunk_exc
                raise PropertyFailure(
                    "[%s] failed at trial %d (seed=%d)\n  minimal=%r\n  error=%s: %s"
                    % (name, trial, seed, minimal, type(err).__name__, err)
                ) from err
        return prop
    return decorator


def check_exhaustive(name, domains, invariant):
    """Exhaustively prove an invariant over the Cartesian product of finite domains."""
    count = 0
    for state in itertools.product(*domains):
        count += 1
        try:
            ok = invariant(*state)
            if ok is False:
                raise AssertionError("invariant returned False")
        except Exception as exc:
            raise PropertyFailure(
                "[%s] exhaustive counterexample after %d states\n  state=%r\n  error=%s: %s"
                % (name, count, state, type(exc).__name__, exc)
            ) from exc
    return count
