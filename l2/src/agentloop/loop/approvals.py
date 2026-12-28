"""What the user has approved, for the calls of the run's present turn (D10).

Approvals are asked for in rounds: all those of one turn together. A round lives in memory
only, and it alone lets a call run. void() ends it, and so does the end of the process; the
next round has new ids. So nothing kept anywhere, in the run's record, in the graph's state
or as a resume value in LangGraph's checkpoint, can approve a call.
"""

import copy
import json
from dataclasses import dataclass, field
from typing import Any

PENDING, APPROVE, REJECT, USED, VOID = "pending", "approve", "reject", "used", "void"
_OPEN = (PENDING, APPROVE, REJECT)  # neither used nor void


def _identity(id: str, tool: str, args: Any) -> str:
    """A call as text: unlike ==, it tells False from 0."""
    return json.dumps([id, tool, args], sort_keys=True, ensure_ascii=False)


@dataclass
class _Round:
    ask: dict
    calls: dict[str, str]  # approval_id → the _identity of the call it is for
    send: dict[str, dict]  # approval_id → the arguments to run that call with
    previewed: set[str]  # the approval_ids asked for with a preview
    reasons: dict[str, str | None] = field(default_factory=dict)
    answered: bool = False  # the graph has been given the decisions
    taken: bool = False  # the approve node has gone on with them


class Approvals:
    """Every approval a run has asked for, by its id, and the round now open.

    ask is what the approve node interrupts with: {calls: [the turn's tool_use ids],
    approvals: [{approval_id, tool_use_id, tool, server, args, send, preview?}],
    failed: {tool_use_id: error}}.
    """

    def __init__(self, recorded: dict[str, str] | None = None):
        """recorded: as fields() gave them to an earlier process."""
        self._states = dict(recorded or {})
        self._round: _Round | None = None

    def fields(self) -> dict:
        """For the run's record."""
        return {"pending_approvals": sum(s == PENDING for s in self._states.values()),
                "approvals": dict(self._states)}

    def state(self, approval_id: str) -> str | None:
        return self._states.get(approval_id)

    # -- the round

    def ask(self, ask: dict) -> None:
        """Open a round."""
        ask = copy.deepcopy(ask)
        requests = ask["approvals"]
        self._round = _Round(
            ask=ask,
            calls={r["approval_id"]: _identity(r["tool_use_id"], r["tool"], r["args"])
                   for r in requests},
            send={r["approval_id"]: r["send"] for r in requests},
            previewed={r["approval_id"] for r in requests if "preview" in r})
        self._states.update({r["approval_id"]: PENDING for r in requests})

    def asked(self, calls: list[str]) -> dict | None:
        """What was asked for these calls (their ids), for the approve node when it is run
        again with the answer. After that None: if it is run once more, the round did not
        do, and all is asked anew."""
        if self._round is None or self._round.taken or self._round.ask["calls"] != calls:
            return None
        self._round.taken = self._round.answered
        return copy.deepcopy(self._round.ask)

    def decide(self, approval_id: str, decision: str, reason: str | None) -> None:
        assert self._round is not None and self._states[approval_id] == PENDING
        self._states[approval_id] = decision
        self._round.reasons[approval_id] = reason

    def undecide(self, approval_id: str) -> None:
        """The decision could not be stored."""
        self._states[approval_id] = PENDING

    @property
    def decided(self) -> bool:
        """Whether a round is open and no decision in it is missing."""
        return self._round is not None and all(
            self._states[id] != PENDING for id in self._round.calls)

    def answer(self) -> dict | None:
        """The decisions for the graph, all at once and only once."""
        if not self.decided or self._round.answered:
            return None
        self._round.answered = True
        return {id: {"decision": self._states[id], "reason": self._round.reasons[id]}
                for id in self._round.calls}

    # -- using them

    def holds(self, approval_id: str | None, call: dict) -> bool:
        """Whether the user's decision on this very call (a tool_use block) can be used."""
        return (self.decided and self._states.get(approval_id) in (APPROVE, REJECT)
                and self._round.calls.get(approval_id)
                == _identity(call["id"], call["name"], call["input"]))

    def use(self, approval_id: str | None, call: dict) -> dict | None:
        """{decision, reason, send, previewed}, the first time; None if holds() does not. To
        be called when the call is about to be sent, with nothing awaited in between that
        waits for anything else (ToolGateway.call's claim)."""
        if not self.holds(approval_id, call):
            return None
        decision, self._states[approval_id] = self._states[approval_id], USED
        return {"decision": decision, "reason": self._round.reasons[approval_id],
                "previewed": approval_id in self._round.previewed,
                "send": copy.deepcopy(self._round.send[approval_id])}

    # -- ending them

    def void(self) -> list[str]:
        """End the round. Returns the approvals not used, decided or not: they are void."""
        self._round = None
        ended = [id for id, state in self._states.items() if state in _OPEN]
        self._states.update(dict.fromkeys(ended, VOID))
        return ended

    def withdraw(self, approval_ids: list[str]) -> None:
        """Forget approvals the store would not take the request for: nobody saw them."""
        for approval_id in approval_ids:
            self._states.pop(approval_id, None)
            if self._round is not None and approval_id in self._round.calls:
                self._round = None

    def saved(self) -> tuple:
        """For restore(), should a void() not come about after all."""
        return dict(self._states), self._round

    def restore(self, saved: tuple) -> None:
        self._states, self._round = saved
