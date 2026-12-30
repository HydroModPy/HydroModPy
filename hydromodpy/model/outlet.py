"""Where the streams and the lakes leave the catchment, so that a discharge is read at its outlet.

The mesh takes a margin around the catchment, and a network goes on in it to the edge of the model.
The reach a gauge sees is the last one of the catchment. The catchment is the set of cells that
drain to the outlet on the descent, the one of the table `budgets`.
"""

from __future__ import annotations

from hydromodpy.budget import Exits
from hydromodpy.model.boundaries import Drain
from hydromodpy.model.descent import catchment_cells
from hydromodpy.model.model import Model
from hydromodpy.model.streams import catchment_reaches, last_reaches


def catchment_exits(model: Model) -> Exits | None:
    """The stations where the water of the streams and the lakes leaves the catchment.

    Without a delineated catchment every reach and every lake counts, so the discharge is what they
    send out of the model. A lake is in the catchment when most of its cells are. The ids of the
    stations are those of the table `timeseries`.

    Parameters
    ----------
    model : Model
        Model of the run. From `Prepared.model`.

    Returns
    -------
    Exits | None
        Stations by the way their water leaves, None without a stream or a lake.
    """
    if not model.rivers and not model.lakes:
        return None
    basin = catchment_cells(model.descent)
    lake_ids = [f"lake:{lake.id}" for lake in model.lakes]
    reach_ids = [reach for net in model.rivers for reach in net.ids]
    if basin is None:
        return Exits(in_catchment=(*reach_ids, *lake_ids), whole_domain=True)

    at_outlet, in_catchment = [], []
    inside = {"lake": [bool(basin[lake.cells].mean() > 0.5) for lake in model.lakes], "reach": []}
    for net in model.rivers:
        here = catchment_reaches(net, basin)
        inside["reach"] += here.tolist()
        last = last_reaches(net, basin)
        at_outlet += [net.ids[reach] for reach in last if net.downstream_of(reach).size]
        # a network ends in the catchment on a lake shore, or where its channel stops
        in_catchment += [net.ids[reach] for reach in here.nonzero()[0]]
    lakes_in = [name for name, held in zip(lake_ids, inside["lake"], strict=True) if held]
    in_catchment += lakes_in

    outlets = [outlet for lake in model.lakes for outlet in lake.outlets]
    drain = next((b for b in model.boundaries if isinstance(b, Drain)), None)
    crosses, feeders = False, set()
    for move in model.transfers:
        if move.from_kind == "drain":
            given = bool(basin[drain.cells[move.from_id]])
        elif move.from_kind == "lake":
            given = inside["lake"][outlets[move.from_id].lake]
        else:
            given = inside["reach"][move.from_id]
        taken = inside[move.to_kind][move.to_id]
        crosses |= given and not taken
        if taken and not given and move.from_kind != "drain":
            # water from upstream of the mesh of the catchment: it does pass at the outlet
            names = reach_ids if move.from_kind == "reach" else lake_ids
            lake = outlets[move.from_id].lake if move.from_kind == "lake" else None
            feeders.add(names[move.from_id if lake is None else lake])
    if not crosses:
        return Exits(tuple(at_outlet), tuple(in_catchment))
    givers = tuple(dict.fromkeys([*in_catchment, *sorted(feeders)]))
    return Exits(tuple(at_outlet), tuple(in_catchment), givers, tuple(in_catchment), True)
