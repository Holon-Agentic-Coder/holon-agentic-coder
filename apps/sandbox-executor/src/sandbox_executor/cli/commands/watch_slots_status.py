from __future__ import annotations

from collections.abc import Mapping

from sandbox_executor.orchestration.slot_card_parking import CardParkingState, SlotCardParking
from sandbox_executor.orchestration.slot_launch_refusal import SlotLaunchRefusals
from sandbox_executor.orchestration.slot_orchestrator import SlotOrchestrator
from sandbox_executor.orchestration.slot_status import build_status_payload
from sandbox_executor.orchestration.slot_status_view import draining_slots, status_queue, status_slots
from sandbox_executor.orchestration.slot_table import load_slot_table


class _UnsavedCardParking(SlotCardParking):
    def _save(self, records: Mapping[str, CardParkingState]) -> None:
        # why: the parked check drops a record whose card changed and saves the rest, which only a pass may do
        return None


class SlotStatusReader(SlotOrchestrator):
    def read_status(self) -> dict[str, object]:
        rows = load_slot_table(self._slot_table_path)
        # why: a finished flow stays running here until a pass settles it, since settling writes state
        running = self._running_slots()
        raw_cards = tuple(self._seams.read_intent_cards())
        now = self._seams.now()
        unparked, cards_by_id, _ = _UnsavedCardParking(self._state_dir).prepare_pass(
            self._queued_entries(raw_cards), raw_cards, self._seams.readiness, now
        )
        refusals = SlotLaunchRefusals(self._state_dir, self._card_stages, self._seams.readiness, _UnsavedCardParking)
        waiting, held = refusals.split_held(unparked, cards_by_id, now)
        unheld = self._resumes.split_held(waiting, cards_by_id, running, persist=False)
        return build_status_payload(
            slots=status_slots(rows, running, draining_slots(rows, running), self._state_dir, self._flow_state_dir),
            queue=(*status_queue(unheld.launchable, ()), *unheld.discovered, *self._resumes.waiting_rows()),
            launch_refusals=held,
        )
