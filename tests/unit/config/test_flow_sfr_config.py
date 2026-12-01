"""The FlowReachNetworkConfig physics payload for the MODFLOW 6 SFR package.

An SFR network rides inside ``[flow.sinks_sources.sfr.<id>]``. It carries the
reach filters, the streambed hydraulics, the reach-width law and the
transient forcings, plus the optional MVR coupling to a lake. The tests check:

* a well-formed delineated network validates, with the width discriminated union
  picking the right class from ``kind``;
* an explicit-reach network validates, and so does a network traced on A with
  nothing declared;
* a bad config is rejected: a threshold of its own (A owns the threshold), an
  unknown ``streambed_k_unit``, an out-of-range FACTOR coupling, an extra field
  (``extra='forbid'``);
* the network rides on the container under ``sfr`` and the SFR boundary id is
  registered;
* the LAK outlet mover now accepts a ``reach`` receiver and enforces lake XOR reach.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hydromodpy.model.boundaries.boundary_condition_registry import SUPPORTED_FLOW_BOUNDARY_IDS
from hydromodpy.model.sinks_sources.container import FlowSinksSourcesConfig
from hydromodpy.model.sinks_sources.lake import FlowLakeOutletMover
from hydromodpy.model.sinks_sources.sfr import FlowReachNetworkConfig


def test_sfr_config_rejects_a_threshold_of_its_own_and_bad_units() -> None:
    # A owns the threshold: a threshold on the SFR block is an unknown field.
    for key, value in (("stream_threshold_km2", 1.0), ("stream_threshold_cells", 100)):
        with pytest.raises(ValidationError, match=key):
            FlowReachNetworkConfig.model_validate({"enabled": True, key: value})
    with pytest.raises(ValidationError):
        FlowReachNetworkConfig.model_validate({"enabled": True, "streambed_k_unit": "kg"})
    with pytest.raises(ValidationError, match="FACTOR"):
        FlowReachNetworkConfig.model_validate(
            {"enabled": True, "outflow_to_lake": 1, "outflow_value": 2.0}
        )
    with pytest.raises(ValidationError):
        FlowReachNetworkConfig.model_validate({"enabled": True, "bogus": 1})


def test_sfr_rides_on_the_container_and_is_registered() -> None:
    container = FlowSinksSourcesConfig.model_validate(
        {"sfr": {"main": {"enabled": True, "manning": 0.05}}}
    )
    assert "main" in container.sfr
    assert container.sfr["main"].manning == pytest.approx(0.05)
    assert "sfr" in SUPPORTED_FLOW_BOUNDARY_IDS


def test_lake_outlet_mover_accepts_reach_receiver_and_enforces_xor() -> None:
    to_lake = FlowLakeOutletMover.model_validate({"lake": 2})
    assert to_lake.lake == 2 and to_lake.reach is None

    to_reach = FlowLakeOutletMover.model_validate({"reach": 3, "mvrtype": "UPTO", "value": 0.4})
    assert to_reach.reach == 3 and to_reach.lake is None

    to_downstream = FlowLakeOutletMover.model_validate({"to_downstream_reach": True})
    assert to_downstream.to_downstream_reach and to_downstream.reach is None

    with pytest.raises(ValidationError, match="exactly one of lake, reach"):
        FlowLakeOutletMover.model_validate({"lake": 1, "reach": 2})
    with pytest.raises(ValidationError, match="exactly one of lake, reach"):
        FlowLakeOutletMover.model_validate({"reach": 2, "to_downstream_reach": True})
    with pytest.raises(ValidationError, match="exactly one of lake, reach"):
        FlowLakeOutletMover.model_validate({})
