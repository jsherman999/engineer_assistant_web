"""Minimal client for TypeSafe's System One endpoint — optional, used only when a key is set.

It is not a chat model: you hand it a block of state plus typed questions and it answers each
with a probability. `noul` questions are yes/no; `choice` questions return a distribution
over options. The course gate and the log-triage ranking use it, and both skip it cleanly
when no key is stored.
"""
import aiohttp

from . import config

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-latest"


class TypeSafeError(Exception):
    pass


def configured() -> bool:
    return bool(config.get("typesafe_api_key"))


def parse_answers(root) -> dict:
    answers = root.get("answers") if isinstance(root, dict) else None
    if not isinstance(answers, dict):
        raise TypeSafeError("Failed to decode the TypeSafe response.")
    out = {"nouls": {}, "choices": {}, "confidence": {}}
    for qid, answer in answers.items():
        if not isinstance(answer, dict):
            continue
        if isinstance(answer.get("noul"), (int, float)):
            out["nouls"][qid] = float(answer["noul"])
        if isinstance(answer.get("probabilities"), dict):
            out["choices"][qid] = answer["probabilities"]
        if isinstance(answer.get("confidence"), (int, float)):
            out["confidence"][qid] = float(answer["confidence"])
    return out


async def ask(state: dict, nouls: list = (), choices: list = ()) -> dict:
    """Every question is asked against the same state in one request."""
    key = config.get("typesafe_api_key")
    if not key:
        raise TypeSafeError("TypeSafe API key is not set.")
    questions = {}
    for q in nouls:
        questions[q["id"]] = {"type": "noul", "instructions": q["instructions"],
                              "criteria": {"true": q["true"], "false": q["false"]}}
    for q in choices:
        questions[q["id"]] = {"type": "choice", "instructions": q["instructions"], "criteria": q["options"]}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.post(ENDPOINT, headers={"authorization": f"Bearer {key}"},
                                    json={"state": state, "model": MODEL, "questions": questions}) as resp:
                if resp.status != 200:
                    raise TypeSafeError(f"TypeSafe API error {resp.status}: {(await resp.text())[:200]}")
                return parse_answers(await resp.json(content_type=None))
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        raise TypeSafeError(str(e)) from e
