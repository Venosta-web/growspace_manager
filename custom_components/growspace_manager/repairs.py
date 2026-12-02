"""Repairs the grower can apply: the Calibration Proposal (ADR-0064 item 7).

A corrected pump flow rate is only ever proposed. The irrigation coordinator
files one Repairs issue per zone while a proposal stands, and withdraws it when
none does — or when the zone itself is gone. **Apply** is this module's fix
flow, which writes the zone's rate through [[Irrigation Change]] and so closes
the issue; nothing here ever applies a rate on its own.

The implicit zone's issue keeps the growspace's own ID, the one the
tank-sourced proposal was filed under before any other zone could have one, so
an issue filed then is still the same issue.

**Ignore** is Home Assistant's own dismissal. It survives every refresh of the
issue, because refreshing never deletes it, and it ends when the issue is
withdrawn: once the zone leaves Disputed or the Tank–Pump Disagreement clears,
the issue is deleted, Home Assistant forgets the dismissal, and a later one
files it afresh.

A ratio that looks like a unit mix-up is filed under the same issue as a
non-fixable one, with no Apply, naming the entity whose unit to check.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from .const import ATTR_GROWSPACE_ID, ATTR_ZONE_ID, DOMAIN
from .domain.calibration_proposal import CalibrationProposal, ProposalSource
from .domain.irrigation_zone import zone_of
from .models.irrigation_zone import IMPLICIT_ZONE_ID
from .service_coordinator_locator import ServiceCoordinatorLocator
from .services.irrigation_change import (
    IrrigationChange,
    IrrigationChangeOperation,
    async_apply_irrigation_change,
)

if TYPE_CHECKING:
    from .models import Growspace
    from .models.irrigation_zone import IrrigationZone

CALIBRATION_PROPOSAL_PREFIX = "calibration_proposal_"
# Between the growspace and a zone other than the implicit one.
_ZONE_SEPARATOR = "__"

# Translation keys, fixable and unit-suspect, by source and by whether the
# growspace shows zones at all: the implicit zone is invisible while it is the
# only one (ADR-0057), and the tank speaks only for such a lone zone.
_TRANSLATION_KEYS: dict[tuple[ProposalSource, bool], tuple[str, str]] = {
    (ProposalSource.TANK, False): ("calibration_proposal", "calibration_unit_suspect"),
    (ProposalSource.METER, False): (
        "calibration_proposal_meter",
        "calibration_unit_suspect_meter",
    ),
    (ProposalSource.METER, True): (
        "calibration_proposal_meter_zone",
        "calibration_unit_suspect_meter_zone",
    ),
}


def calibration_proposal_issue_id(
    growspace_id: str, zone_id: str = IMPLICIT_ZONE_ID
) -> str:
    """Return a zone's Calibration Proposal issue: one zone, one issue."""
    if zone_id == IMPLICIT_ZONE_ID:
        return f"{CALIBRATION_PROPOSAL_PREFIX}{growspace_id}"
    return f"{_zone_issue_prefix(growspace_id)}{zone_id}"


def _zone_issue_prefix(growspace_id: str) -> str:
    """Return what every issue of a zone other than the implicit one starts with."""
    return f"{CALIBRATION_PROPOSAL_PREFIX}{growspace_id}{_ZONE_SEPARATOR}"


@callback
def async_file_calibration_proposals(
    hass: HomeAssistant,
    growspace: Growspace,
    proposals: Mapping[str, CalibrationProposal | None],
) -> None:
    """File each zone's proposal, withdraw the rest, and any of a zone now gone."""
    filed = set()
    for zone in growspace.irrigation_zones:
        filed.add(_async_file(hass, growspace, zone, proposals.get(zone.id)))
    zone_issues = _zone_issue_prefix(growspace.id)
    for domain, issue_id in list(ir.async_get(hass).issues):
        if (
            domain == DOMAIN
            and issue_id.startswith(zone_issues)
            and issue_id not in filed
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


def _async_file(
    hass: HomeAssistant,
    growspace: Growspace,
    zone: IrrigationZone,
    proposal: CalibrationProposal | None,
) -> str:
    """File one zone's proposal as a Repairs issue, or withdraw it when there is none.

    Return the zone's issue ID either way.
    """
    issue_id = calibration_proposal_issue_id(growspace.id, zone.id)
    if proposal is None:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return issue_id
    zoned = len(growspace.irrigation_zones) > 1
    fixable_key, unit_key = _TRANSLATION_KEYS[(proposal.source, zoned)]
    placeholders = {
        "growspace": growspace.name,
        "zone": zone.name or zone.id,
        "configured": f"{proposal.configured_ml_per_sec:g}",
        "proposed": f"{proposal.proposed_ml_per_sec:g}",
        "evidence_count": str(proposal.evidence_count),
        "median_ratio": f"{proposal.median_ratio:.2f}",
        "entity": ", ".join(proposal.entities),
    }
    if (mix_up := proposal.mix_up) is not None:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=unit_key,
            translation_placeholders={
                **placeholders,
                "factor": f"{mix_up.factor:g}",
                "units": mix_up.units,
            },
        )
        return issue_id
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=fixable_key,
        translation_placeholders=placeholders,
        data={
            ATTR_GROWSPACE_ID: growspace.id,
            ATTR_ZONE_ID: zone.id,
            "configured_ml_per_sec": proposal.configured_ml_per_sec,
            "proposed_ml_per_sec": proposal.proposed_ml_per_sec,
        },
    )
    return issue_id


class CalibrationProposalRepairFlow(RepairsFlow):
    """Apply the proposed flow rate, exactly as it was shown, or nothing."""

    def __init__(
        self,
        growspace_id: str,
        configured: float,
        proposed: float,
        zone_id: str = IMPLICIT_ZONE_ID,
    ) -> None:
        """Hold the proposal the grower is looking at."""
        self._growspace_id = growspace_id
        self._zone_id = zone_id
        self._configured = configured
        self._proposed = proposed

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the proposal."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Write the proposed rate through Irrigation Change once confirmed.

        A rate changed since the proposal was made means the proposal no longer
        describes the zone, so it is refused rather than applied on top. The
        coordinator withdraws it on its next tick. A zone that is gone has
        nothing left to correct, and its issue is withdrawn at once.
        """
        if user_input is None:
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, self.issue_id)
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders=(
                    issue.translation_placeholders if issue is not None else None
                ),
            )
        try:
            coordinator = ServiceCoordinatorLocator.get_for_service_call(
                self.hass, {ATTR_GROWSPACE_ID: self._growspace_id}
            )
        except ServiceValidationError:
            coordinator = None
        growspace = (
            coordinator.growspaces.get(self._growspace_id)
            if coordinator is not None
            else None
        )
        if coordinator is None or growspace is None:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="growspace_missing")
        try:
            zone = zone_of(growspace, self._zone_id)
        except KeyError:
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
            return self.async_abort(reason="zone_missing")
        if zone.pump_flow_rate_ml_per_sec != self._configured:
            return self.async_abort(reason="proposal_stale")
        await async_apply_irrigation_change(
            coordinator,
            self._growspace_id,
            IrrigationChange(
                operation=IrrigationChangeOperation.CALIBRATION,
                values={"pump_flow_rate_ml_per_sec": self._proposed},
            ),
            zone_id=zone.id,
        )
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the fix flow for a fixable issue this integration filed."""
    if issue_id.startswith(CALIBRATION_PROPOSAL_PREFIX) and data is not None:
        # A proposal filed before zones could have one names none: it was the
        # implicit zone's.
        return CalibrationProposalRepairFlow(
            growspace_id=str(data[ATTR_GROWSPACE_ID]),
            configured=float(data["configured_ml_per_sec"] or 0.0),
            proposed=float(data["proposed_ml_per_sec"] or 0.0),
            zone_id=str(data.get(ATTR_ZONE_ID) or IMPLICIT_ZONE_ID),
        )
    raise ValueError(f"Growspace Manager has no fix for issue {issue_id}")
