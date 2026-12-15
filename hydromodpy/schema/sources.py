"""The licence and the facts of each data source this build reads, stated once.

A run used to tell a reader it may be reused under ``CC-BY-4.0``, a licence
nobody chose. The honest answer comes from the inputs: each source states its
licence here as an SPDX id, a fetch writes it in the sidecar of the file, and
the sidecar is what carries it from then on. A run rolls up the licences the
sidecars of what it read state, and a single unknown member makes the whole
run ``LicenseRef-undetermined``.

A claim is written here only when the publisher states it, on a page this
module names (``licence_pages``) and was read on the date it names
(``licence_checked``). The confidence stays ``assumed``: the publisher states
the licence of its dataset, and no file this build fetched is checked one by
one. ``declared`` is kept for a licence a user writes in a sidecar. A source
whose licence cannot be established stays undetermined, with the reason
beside it. A wrong entry is worse than an absent one: it is a legal statement
about somebody else's data.

Beside the licence, an entry carries what a reference page needs about the
source: ``coverage``, ``resolution``, ``period``, ``update``,
``authentication``, ``limits`` and the ``cache`` layout of the files a fetch
leaves in a workspace. A field is filled only with what the publisher's page
or the adapter code says, and stays ``None`` otherwise. ``facts_pages`` lists
the pages the facts were read on.

The registry is keyed by the slugs the code already writes: the ``source``
field of a data section, of a catalog entry and of a sidecar. The three
sources of the data-source port (``bdtopage``, ``euhydro``, ``osm``) carry the
same slugs.

This module lives in ``schema`` because both ends need it: ``data`` fills the
licence of a sidecar at fetch time, ``results`` rolls up what the sidecars
state at seal time, and both may import ``schema`` without a new edge in the
layer matrix.
"""

from __future__ import annotations

import json
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from hydromodpy.core.licensing import UNDETERMINED_LICENSE

Confidence = Literal["declared", "assumed", "undetermined"]

_CONFIDENCE_ORDER: tuple[Confidence, ...] = ("undetermined", "assumed", "declared")

InputState = Literal["raw", "conditioned"]
"""How far from its origin a file was carried when it was sealed.

``raw`` for the bytes a provider answered with, ``conditioned`` for a file the
pipeline rewrote on the way. A source that hands a file back states which one
it is, and the run records it, so two inputs with the same digest and different
states stay two different facts about what was read.
"""


@dataclass(frozen=True, slots=True)
class Licence:
    """The licence of one resource, and how sure this repository is of it."""

    spdx: str = UNDETERMINED_LICENSE
    url: str | None = None
    attribution: str | None = None
    share_alike: bool = False
    confidence: Confidence = "undetermined"

    def to_document(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "spdx": self.spdx,
            "share_alike": self.share_alike,
            "confidence": self.confidence,
        }
        if self.url is not None:
            document["url"] = self.url
        if self.attribution is not None:
            document["attribution"] = self.attribution
        return document


UNDETERMINED = Licence()
"""The licence of every resource nobody declared one for."""


@dataclass(frozen=True, slots=True)
class LicenceRollup:
    """What the whole input set allows, computed from its members."""

    expression: str
    redistributable: bool
    share_alike: bool
    confidence: Confidence
    attribution: tuple[str, ...] = ()


def roll_up_licences(licences: Iterable[Licence]) -> LicenceRollup:
    """Combine per-resource licences into what the job as a whole allows.

    Never a refusal: an input set whose licences are unknown is recorded as
    unknown and sealed, because refusing to seal on a licence heuristic loses
    the results of a run that already happened.
    """
    members = tuple(licences)
    if not members:
        return LicenceRollup(
            expression=UNDETERMINED_LICENSE,
            redistributable=False,
            share_alike=False,
            confidence="undetermined",
        )
    tokens = sorted({licence.spdx for licence in members})
    expression = tokens[0] if len(tokens) == 1 else " AND ".join(tokens)
    confidence = _CONFIDENCE_ORDER[
        min(_CONFIDENCE_ORDER.index(licence.confidence) for licence in members)
    ]
    attribution = tuple(sorted({licence.attribution for licence in members if licence.attribution}))
    return LicenceRollup(
        expression=expression,
        redistributable=all(licence.spdx != UNDETERMINED_LICENSE for licence in members),
        share_alike=any(licence.share_alike for licence in members),
        confidence=confidence,
        attribution=attribution,
    )


SIDECAR_SUFFIX = ".json"
"""Suffix of the provenance sidecar next to a raw input file.

The same value as ``hydromodpy.data.provenance.sidecars.SIDECAR_SUFFIX``. ``schema`` may
not import ``data``, so a test holds the two equal.
"""

LICENCES_CHECKED = "2026-10-09"
"""The day the licences below were read on the publishers' pages."""

COPERNICUS_LICENCE_ID = "LicenseRef-Copernicus-1159-2013"
"""Free, full and open access under Delegated Regulation (EU) No 1159/2013.

SPDX has no id for it, so it is a ``LicenseRef``: the conditions are to inform
the public of the source, to state any adaptation, and not to suggest an EU
endorsement.
"""

_ETALAB_URL = "https://www.etalab.gouv.fr/licence-ouverte-open-licence/"
_COPERNICUS_URL = "https://eur-lex.europa.eu/eli/reg_del/2013/1159/oj"
_ODBL_URL = "https://www.openstreetmap.org/copyright"


@dataclass(frozen=True, slots=True)
class CacheLayout:
    """Where a fetch leaves its files under a workspace, and how they are named."""

    folder: str
    """The folder under the workspace root, for example ``data/hydrography``."""
    pattern: str
    """A glob that matches the file names, ``<...>`` standing for a token."""
    format: str
    """The file format."""
    note: str | None = None
    """What else sits beside the files."""

    def to_document(self) -> dict[str, Any]:
        return {
            "folder": self.folder,
            "pattern": self.pattern,
            "format": self.format,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class SourceEntry:
    """One data source: who publishes it, its licence, why we say so, and where it is read."""

    slug: str
    publisher: str | None
    licence: Licence
    basis: str
    hosts: tuple[str, ...] = ()
    """The network hosts a fetch contacts; empty for a source read or built locally."""
    licence_pages: tuple[str, ...] = ()
    """The pages that state the licence, on or about the publisher's own site."""
    licence_checked: str | None = None
    """The ISO date those pages were read."""
    facts_pages: tuple[str, ...] = ()
    """The pages the coverage, resolution, period and limits were read on."""
    coverage: str | None = None
    resolution: str | None = None
    period: str | None = None
    update: str | None = None
    authentication: str | None = None
    limits: str | None = None
    cache: tuple[CacheLayout, ...] = ()
    """The files a fetch leaves in a workspace; empty when it leaves none."""

    def to_document(self) -> dict[str, Any]:
        """Render the entry as the plain object a documentation generator reads."""
        return {
            "slug": self.slug,
            "publisher": self.publisher,
            "licence": self.licence.to_document(),
            "basis": self.basis,
            "hosts": list(self.hosts),
            "licence_pages": list(self.licence_pages),
            "licence_checked": self.licence_checked,
            "facts_pages": list(self.facts_pages),
            "coverage": self.coverage,
            "resolution": self.resolution,
            "period": self.period,
            "update": self.update,
            "authentication": self.authentication,
            "limits": self.limits,
            "cache": [layout.to_document() for layout in self.cache],
        }


def _undetermined(
    slug: str,
    publisher: str | None,
    reason: str,
    *,
    hosts: tuple[str, ...] = (),
    **facts: Any,
) -> SourceEntry:
    return SourceEntry(slug, publisher, UNDETERMINED, reason, hosts, **facts)


def _etalab(attribution: str) -> Licence:
    return Licence(
        spdx="etalab-2.0", url=_ETALAB_URL, attribution=attribution, confidence="assumed"
    )


_WORKSPACE_NOTE = (
    "Each file has a sidecar named after it with a '.json' suffix, which holds its "
    "source, digest and licence."
)

_GEOPF_RATE_LIMITS = (
    "cartes.gouv.fr terms: WFS 30 requests/s, WMS-Raster 40 requests/s, download "
    "5 requests per 5 s with a 5 minute ban; over the limit the service answers 429."
)

# The sentences below were read on LICENCES_CHECKED. Each licence line names the
# page that states it. Nothing is copied from memory.

_ENTRIES: tuple[SourceEntry, ...] = (
    SourceEntry(
        slug="brgm_1m",
        publisher="BRGM",
        licence=_etalab("Source: BRGM, 1:1M geological map of France"),
        basis=(
            "BRGM states on InfoTerre: 'Les Données disponibles sur le site InfoTerre "
            "sont soumises à la licence Ouverte / Open Licence Etalab Version 2.0', "
            "unless an exception is shown, with the source (BRGM) and the date of last "
            "update to cite and the data not to be altered. The 1:1M download form "
            "points to those terms and links the archive the adapter fetches "
            "(data/variables/geology/apis/brgm_1m.py)."
        ),
        hosts=("infoterre.brgm.fr",),
        licence_pages=(
            "https://infoterre.brgm.fr/page/conditions-dutilisation-donnees",
            "https://infoterre.brgm.fr/formulaire/telechargement-carte-geologique-metropolitaine-11-000-000",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://infoterre.brgm.fr/formulaire/telechargement-carte-geologique-metropolitaine-11-000-000",
        ),
        coverage="Metropolitan France.",
        resolution="Vector map at 1:1 000 000, 6th revised edition, six information layers.",
        period="One edition of a map, not a time series.",
        authentication="None: the adapter fetches the archive by plain HTTP.",
        cache=(
            CacheLayout(
                folder="data/geology",
                pattern="geology_brgm_1m_*.gpkg",
                format="GeoPackage",
                note=(
                    "geology_brgm_1m_france.gpkg is the whole country, built once from the "
                    "archive FR_vecteur.zip kept beside it; geology_brgm_1m_<bbox hash>.gpkg "
                    "is the crop of one request. " + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="brgm_50k",
        publisher="BRGM",
        licence=_etalab("Source: BRGM, BD Charm-50 harmonised geological map"),
        basis=(
            "BRGM states on InfoTerre: 'Les Données disponibles sur le site InfoTerre "
            "sont soumises à la licence Ouverte / Open Licence Etalab Version 2.0', "
            "unless an exception is shown, with the source (BRGM) and the date of last "
            "update to cite and the data not to be altered. The BD Charm-50 download "
            "form points to those terms."
        ),
        hosts=("infoterre.brgm.fr",),
        licence_pages=(
            "https://infoterre.brgm.fr/page/conditions-dutilisation-donnees",
            "https://infoterre.brgm.fr/formulaire/telechargement-cartes-geologiques-departementales-150-000-bd-charm-50",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://infoterre.brgm.fr/formulaire/telechargement-cartes-geologiques-departementales-150-000-bd-charm-50",
        ),
        coverage="Metropolitan France: 95 departments available, one archive each.",
        resolution=(
            "Vector, harmonised departmental maps at 1:50 000, six information layers; "
            "the adapter reads the S_FGEOL layer in EPSG:2154."
        ),
        period="One edition of a map, not a time series.",
        update="The BRGM download page was last updated on 2021-05-06.",
        authentication="None: the adapter fetches each department archive by plain HTTP.",
        cache=(
            CacheLayout(
                folder="data/geology",
                pattern="geology_brgm_50k_*.gpkg",
                format="GeoPackage",
                note=(
                    "geology_brgm_50k_<bbox hash>.gpkg is the merged crop of one request. "
                    "The departments it was built from stay in departments_50k/ "
                    "(GEO050K_HARM_<code>.zip and one GeoPackage per department). "
                    + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="ocsge",
        publisher="IGN",
        licence=_etalab("Source: IGN, OCS GE"),
        basis=(
            "IGN publishes the dataset 'OCS GE' on data.gouv.fr under its own organisation "
            "with the licence 'lov2', the Licence Ouverte / Open Licence version 2.0. The "
            "metadata shipped in each archive set no use constraint ('Aucune contrainte, "
            "ouvert a tous')."
        ),
        hosts=("data.geopf.fr",),
        licence_pages=("https://www.data.gouv.fr/datasets/ocs-ge",),
        licence_checked="2026-11-21",
        facts_pages=(
            "https://data.geopf.fr/telechargement/resource/OCSGE",
            "https://www.data.gouv.fr/datasets/ocs-ge",
        ),
        coverage=(
            "France, one archive per department and edition; 98 departments listed by the "
            "download service on 2026-11-21, with 2.0 editions from 2017 onwards."
        ),
        resolution=(
            "Vector land cover at large scale; the adapter burns on a 10 m grid in EPSG:2154 "
            "either the covers CS1.1.1.1 (built) and CS1.1.1.2 (unbuilt sealed) as the "
            "sealed share, or the infiltration ratio the section writes for each other cover."
        ),
        period="One edition per department every three years or so, named by its year.",
        update="Departments are delivered edition by edition; the year is pinned in the config.",
        authentication="None: the adapter fetches each department archive by plain HTTP.",
        cache=(
            CacheLayout(
                folder="data/impervious",
                pattern="impervious_ocsge_*.tif",
                format="GeoTIFF",
                note=(
                    "impervious_ocsge_<year>_<hash>.tif is the 10 m sealed share of one "
                    "request. The department archives (about 200 MB each) stay once per "
                    "machine in the ocsge folder of the HydroModPy user cache, shared by "
                    "every family and project. " + _WORKSPACE_NOTE
                ),
            ),
            CacheLayout(
                folder="data/infiltration_ratio",
                pattern="infiltration_ratio_ocsge_*.tif",
                format="GeoTIFF",
                note=(
                    "infiltration_ratio_ocsge_<year>_<hash>.tif is the 10 m ratio of one "
                    "request and one table of ratios; the sealed covers are nodata. "
                    + _WORKSPACE_NOTE
                ),
            ),
            CacheLayout(
                folder="data/curve_number",
                pattern="curve_number_ocsge_*.tif",
                format="GeoTIFF",
                note=(
                    "curve_number_ocsge_<year>_<hash>.tif is the 10 m GCN250 curve number of "
                    "one request, soil group and class table; the sealed covers are nodata. "
                    + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="worldcover",
        publisher="ESA WorldCover consortium (VITO)",
        licence=Licence(
            spdx="CC-BY-4.0",
            url="https://creativecommons.org/licenses/by/4.0/",
            attribution=(
                "ESA WorldCover project / Contains modified Copernicus Sentinel data "
                "processed by ESA WorldCover consortium"
            ),
            confidence="assumed",
        ),
        basis=(
            "The Registry of Open Data on AWS entry of ESA WorldCover, maintained by VITO, "
            "gives 'License: CC-BY 4.0'; the bucket readme gives the attribution text."
        ),
        hosts=("esa-worldcover.s3.eu-central-1.amazonaws.com",),
        licence_pages=(
            "https://raw.githubusercontent.com/awslabs/open-data-registry/main/datasets/esa-worldcover-vito.yaml",
            "https://esa-worldcover.s3.amazonaws.com/readme.html",
        ),
        licence_checked="2026-11-21",
        facts_pages=(
            "https://raw.githubusercontent.com/awslabs/open-data-registry/main/datasets/esa-worldcover-vito.yaml",
        ),
        coverage="The world, in tiles of 3 by 3 degrees.",
        resolution=(
            "Raster land cover at 10 m in EPSG:4326, eleven classes; the adapters read "
            "class 50, built-up, as sealed, or send every class to the ESA CCI legend "
            "for its GCN250 curve number."
        ),
        period="Two maps, 2020 (algorithm v100) and 2021 (v200).",
        update="Yearly in the registry entry; two maps published so far.",
        authentication="None: the adapter reads the window of its box from the public bucket.",
        cache=(
            CacheLayout(
                folder="data/impervious",
                pattern="impervious_worldcover_*.tif",
                format="GeoTIFF",
                note="impervious_worldcover_<year>_<hash>.tif. " + _WORKSPACE_NOTE,
            ),
            CacheLayout(
                folder="data/curve_number",
                pattern="curve_number_worldcover_*.tif",
                format="GeoTIFF",
                note=(
                    "curve_number_worldcover_<year>_<hash>.tif, the GCN250 curve number of "
                    "one request, soil group and class table. " + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="bdalti",
        publisher="IGN",
        licence=_etalab("Source: IGN, BD ALTI"),
        basis=(
            "IGN, publishing on data.gouv.fr under its own organisation, gives BD ALTI "
            "the 'Licence Ouverte / Open Licence version 2.0'. The cartes.gouv.fr terms "
            "add that a Geoplateforme dataset without another licence falls under the "
            "Licence Ouverte Etalab."
        ),
        hosts=("data.geopf.fr",),
        licence_pages=(
            "https://www.data.gouv.fr/datasets/bd-alti-r-1",
            "https://cartes.gouv.fr/cgu",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.data.gouv.fr/datasets/bd-alti-r-1",
            "https://cartes.gouv.fr/cgu",
        ),
        coverage=(
            "Metropolitan and overseas France except French Polynesia, New Caledonia and "
            "Wallis and Futuna. The adapter takes a box in EPSG:2154."
        ),
        resolution=(
            "Regular grid, 25 m (75 m also published); the adapter assembles the 25 m "
            "ASC archives of the departments the box covers."
        ),
        period="Records from 2011-01-01 to 2023-10-04.",
        update="Irregular, from RGE ALTI.",
        authentication=(
            "None sent by the adapter. The cartes.gouv.fr terms say some APIs may need an "
            "account, according to their documentation."
        ),
        limits=_GEOPF_RATE_LIMITS,
        cache=(
            CacheLayout(
                folder="data/dem/processed",
                pattern="dem_ign_geoplateforme_bdalti_*.tif",
                format="GeoTIFF",
                note=(
                    "dem_ign_geoplateforme_bdalti_25m_<hash>.tif is the merged crop of one "
                    "request. The department archives stay in data/dem/raw_ign and "
                    "data/dem/extracted_ign."
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="rgealti",
        publisher="IGN",
        licence=_etalab("Source: IGN, RGE ALTI"),
        basis=(
            "IGN, publishing on data.gouv.fr under its own organisation, gives RGE ALTI "
            "the 'Licence Ouverte / Open Licence version 2.0'. The cartes.gouv.fr terms "
            "add that a Geoplateforme dataset without another licence falls under the "
            "Licence Ouverte Etalab."
        ),
        hosts=("data.geopf.fr",),
        licence_pages=(
            "https://www.data.gouv.fr/datasets/rge-alti-r",
            "https://cartes.gouv.fr/cgu",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.data.gouv.fr/datasets/rge-alti-r",
            "https://cartes.gouv.fr/cgu",
        ),
        coverage=(
            "Metropolitan and overseas France except French Polynesia, New Caledonia and "
            "Wallis and Futuna. It holds nodata over the zones closed to aerial capture. "
            "The adapter takes a box in EPSG:2154."
        ),
        resolution=("Regular grid, 1 m or 5 m, fetched by extent from the WMS-Raster service."),
        period=(
            "From 2009-01-01 to 2024-11-26; its updates stopped in 2024, pending the "
            "LiDAR HD survey."
        ),
        update="Irregular, stopped in 2024.",
        authentication=(
            "None sent by the adapter. The cartes.gouv.fr terms say some APIs may need an "
            "account, according to their documentation."
        ),
        limits=_GEOPF_RATE_LIMITS,
        cache=(
            CacheLayout(
                folder="data/dem/processed",
                pattern="dem_ign_geoplateforme_rgealti_*.tif",
                format="GeoTIFF",
                note="dem_ign_geoplateforme_rgealti_<resolution>_<hash>.tif is one request.",
            ),
        ),
    ),
    SourceEntry(
        slug="bdtopo",
        publisher="IGN",
        licence=_etalab("Source: IGN, BD TOPO roads and railways"),
        basis=(
            "IGN, publishing on data.gouv.fr under its own organisation, gives BD TOPO "
            "the 'Licence Ouverte / Open Licence version 2.0'. The WFS capabilities point "
            "to the cartes.gouv.fr terms and state 'Fees: none'."
        ),
        hosts=("data.geopf.fr",),
        licence_pages=(
            "https://www.data.gouv.fr/datasets/bd-topo-r",
            "https://cartes.gouv.fr/cgu",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.data.gouv.fr/datasets/bd-topo-r",
            "https://cartes.gouv.fr/cgu",
        ),
        coverage=(
            "Metropolitan France and several overseas territories. The adapter reads the "
            "road and railway layers over a box in EPSG:2154."
        ),
        resolution="3D vector objects of metric precision.",
        period="Editions from 2008-03-18 to 2026-09-15; the code pins no edition.",
        update="Quarterly editions, with a weekly BDTOPO Express edition since May 2025.",
        authentication="None sent by the adapter.",
        limits=_GEOPF_RATE_LIMITS,
        cache=(
            CacheLayout(
                folder="data/crossings",
                pattern="crossings_bdtopo_*.gpkg",
                format="GeoPackage",
                note="crossings_bdtopo_<bbox hash>.gpkg. " + _WORKSPACE_NOTE,
            ),
        ),
    ),
    SourceEntry(
        slug="osm",
        publisher="OpenStreetMap contributors",
        licence=Licence(
            spdx="ODbL-1.0",
            url=_ODBL_URL,
            attribution="© OpenStreetMap contributors",
            share_alike=True,
            confidence="assumed",
        ),
        basis=(
            "openstreetmap.org/copyright states that the data is licensed under the Open "
            "Data Commons Open Database License (ODbL), and asks to credit OpenStreetMap "
            "and its contributors and to make clear the data is under the ODbL. Overpass "
            "serves that data."
        ),
        hosts=("overpass-api.de",),
        licence_pages=(_ODBL_URL,),
        licence_checked=LICENCES_CHECKED,
        facts_pages=("https://dev.overpass-api.de/overpass-doc/en/preface/commons.html",),
        coverage="The adapter asks Overpass for the waterways inside a box.",
        period="The current database: the query carries no date clause.",
        authentication="None.",
        limits=(
            "Public Overpass instance: about 10 000 requests and 1 GB of download per day "
            "per user, a default timeout of 180 s and 512 MiB of memory per query."
        ),
        cache=(
            CacheLayout(
                folder="data/hydrography",
                pattern="hydrography_osm_*.gpkg",
                format="GeoPackage",
                note="hydrography_osm_<bbox hash>.gpkg. " + _WORKSPACE_NOTE,
            ),
        ),
    ),
    SourceEntry(
        slug="bdtopage",
        publisher="Sandre / OFB",
        licence=_etalab("Source: Sandre (OFB, IGN), BD Topage"),
        basis=(
            "The Sandre atlas record of the 2026 BD Topage reaches (Tronçons "
            "hydrographiques - Métropole 2026) lists 'Licence Ouverte 2.0' and links the "
            "Etalab v2.0 text. The WFS capabilities add 'Fees: no conditions apply' and "
            "'accés libre ... pour tous les usages y compris commerciaux'."
        ),
        hosts=("services.sandre.eaufrance.fr",),
        licence_pages=(
            "https://www.sandre.eaufrance.fr/atlas/srv/api/records/14918811-c13c-481c-9dbe-2487b5436b24",
            "https://www.sandre.eaufrance.fr/atlas/srv/api/records/37c9509d-4ee4-4723-97ad-035a859215b3",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.sandre.eaufrance.fr/atlas/srv/api/records/14918811-c13c-481c-9dbe-2487b5436b24",
            "https://services.sandre.eaufrance.fr/geo/sandre?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetCapabilities",
        ),
        coverage=(
            "Metropolitan France (layer sa:TronconHydrographique_FXX_Topage2026); an "
            "overseas layer is refused by the adapter."
        ),
        resolution="Vector reaches, for scales from 1:5 000 to 1:50 000, to 1 m.",
        period="The 2026 vintage; a new vintage changes the layer name.",
        update="Annual.",
        authentication="None: free access.",
        limits=(
            "No limit stated. The adapter pages by COUNT and follows the announced total "
            "because the server returns short pages."
        ),
        cache=(
            CacheLayout(
                folder="data/hydrography",
                pattern="hydrography_bdtopage_*.gpkg",
                format="GeoPackage",
                note=(
                    "hydrography_bdtopage_<bbox hash>.gpkg is the full answer, in EPSG:2154. "
                    "hydrography_bdtopage_permanent_<bbox hash>.gpkg holds only its "
                    "permanent reaches and is not a row of the data cache. " + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="roe",
        publisher="Sandre / OFB",
        licence=_etalab("Source: Sandre (OFB), ROE obstacles to flow"),
        basis=(
            "The Sandre atlas record 'Obstacles à l'écoulement - Métropole' lists "
            "'Licence Ouverte Etalab' as its use limitation and 'Pas de restriction "
            "d'accès public'. The WFS capabilities state 'Fees: no conditions apply'."
        ),
        hosts=("services.sandre.eaufrance.fr",),
        licence_pages=(
            "https://www.sandre.eaufrance.fr/atlas/srv/api/records/070df464-73d3-4c00-be2f-93f2a97ef8f5",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.sandre.eaufrance.fr/atlas/srv/api/records/070df464-73d3-4c00-be2f-93f2a97ef8f5",
            "https://services.sandre.eaufrance.fr/geo/obs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetCapabilities",
        ),
        coverage="Metropolitan France (layer sa:ObstEcoul_FXX), one point per obstacle.",
        resolution="Points, equivalent scale 1:50 000.",
        period="The record gives no temporal extent; it was revised on 2026-10-08 at the check.",
        update="Weekly.",
        authentication="None: free access.",
        cache=(
            CacheLayout(
                folder="data/crossings",
                pattern="crossings_roe_*.gpkg",
                format="GeoPackage",
                note="crossings_roe_<bbox hash>.gpkg. " + _WORKSPACE_NOTE,
            ),
        ),
    ),
    SourceEntry(
        slug="euhydro",
        publisher="Copernicus Land Monitoring Service (EEA)",
        licence=Licence(
            spdx=COPERNICUS_LICENCE_ID,
            url=_COPERNICUS_URL,
            attribution="Source: Copernicus Land Monitoring Service, EU-Hydro, European Environment Agency",
            confidence="assumed",
        ),
        basis=(
            "The EEA catalogue record that links the MapServer the adapter reads says: "
            "'Free, full and open access to the products and services of the Copernicus "
            "Land Monitoring Service is made on the conditions that' the source is "
            "attributed, any modification is stated, and no EU endorsement is suggested "
            "(Delegated Regulation (EU) No 1159/2013, limitation on public access "
            "'noLimitations'). That is not an SPDX licence, so the id is a LicenseRef."
        ),
        hosts=("image.discomap.eea.europa.eu",),
        licence_pages=(
            "https://sdi.eea.europa.eu/catalogue/srv/api/records/801dc3ca-339d-4e27-9a18-08b6934efe34",
            "https://sdi.eea.europa.eu/catalogue/copernicus/api/records/393359a7-7ebd-4a52-80ac-1a18d5f3db9c",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://sdi.eea.europa.eu/catalogue/copernicus/api/records/393359a7-7ebd-4a52-80ac-1a18d5f3db9c",
            "https://image.discomap.eea.europa.eu/arcgis/rest/services/EUHydro/EUHydro_RiverNetworkDatabase/MapServer?f=pjson",
        ),
        coverage=(
            "The EEA39 countries (service description), from 27.4 to 71.4 degrees N and "
            "-31.6 to 44.8 degrees E, plus French overseas departments."
        ),
        resolution=(
            "Photo-interpreted river network by Strahler order, equivalent scale 1:50 000, "
            "minimum mapping unit 1 ha (EEA record of the 2006-2012 database, v1.3)."
        ),
        period="Reference period 2006-01-01 to 2012-12-31.",
        update="The EEA record of the 2006-2012 database (v1.3) gives its maintenance as continual.",
        authentication="None.",
        limits="At most 1000 records per request (service setting); the adapter pages.",
        cache=(
            CacheLayout(
                folder="data/hydrography",
                pattern="hydrography_euhydro_*.gpkg",
                format="GeoPackage",
                note="hydrography_euhydro_<bbox hash>.gpkg. " + _WORKSPACE_NOTE,
            ),
        ),
    ),
    SourceEntry(
        slug="hubeau",
        publisher="Hub'Eau (OFB / BRGM)",
        licence=_etalab(
            "Source: Hub'Eau, with the author of each dataset as named on its API page"
        ),
        basis=(
            "The Hub'Eau terms of use state: 'La réutilisation des Jeux de données est "
            "régie par la licence ouverte Etalab' and ask the user to cite the author of "
            "the datasets. They call the APIs 'libres d'accès et d'utilisation'."
        ),
        hosts=("hubeau.eaufrance.fr",),
        licence_pages=("https://hubeau.eaufrance.fr/page/conditions-generales",),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://hubeau.eaufrance.fr/page/api-hydrometrie",
            "https://hubeau.eaufrance.fr/page/api-piezometrie",
            "https://hubeau.eaufrance.fr/page/api-ecoulement",
            "https://hubeau.eaufrance.fr/page/api-qualite-cours-deau",
            "https://hubeau.eaufrance.fr/page/api-qualite-nappes",
        ),
        coverage=(
            "Hydrometry: the French network of about 5000 stations (PHyC). Groundwater "
            "levels (ADES) and groundwater quality: all of France. River quality "
            "(Naiades): all of France including overseas departments. Stream flow state "
            "(ONDE): metropolitan France with Corsica, over 3200 stations."
        ),
        resolution=(
            "Station time series. Hydrometry: observations every 5 to 60 minutes, with "
            "daily and monthly elaborated values. Stream flow state: visual observations "
            "in the summer period. The adapters read stations, not grids."
        ),
        period=(
            "Hydrometry: real-time observations keep one month of history, elaborated "
            "daily and monthly discharge cover the whole history, since 1900 for some "
            "stations. Stream flow state: more than 10 years. Groundwater quality: over "
            "100 million analyses at the start of 2021. The other APIs state no start date."
        ),
        update=(
            "Hydrometry: every 5 minutes for real-time values, daily for elaborated ones. "
            "Groundwater levels: daily. Groundwater and river quality: synchronised with "
            "their source databases."
        ),
        authentication="None: the terms ask for no registration and the adapters send no key.",
        limits=(
            "No limit stated on the terms page, which asks users to minimise resource "
            "use by filtering and compressing."
        ),
        cache=(
            CacheLayout(
                folder="data/hydrometry",
                pattern="hydrometry_hubeau_*.csv",
                format="CSV",
                note=(
                    "hydrometry_hubeau_<station>_<start>_<end>_<frequency>.csv, one per "
                    "station; hydrometry_hubeau_LOC.csv lists the station locations. "
                    + _WORKSPACE_NOTE
                ),
            ),
            CacheLayout(
                folder="data/piezometry",
                pattern="piezometry_hubeau_*.csv",
                format="CSV",
                note="Same naming as hydrometry, with the prefix piezometry.",
            ),
            CacheLayout(
                folder="data/intermittency",
                pattern="intermittency_hubeau_*.csv",
                format="CSV",
                note="Same naming as hydrometry, with the prefix intermittency.",
            ),
            CacheLayout(
                folder="data/water_quality",
                pattern="waterquality_hubeau_*.csv",
                format="CSV",
                note="Same naming as hydrometry, with the prefix waterquality (no underscore).",
            ),
        ),
    ),
    SourceEntry(
        slug="sim2",
        publisher="Meteo-France, served by GeoSAS",
        licence=_etalab("Source : Météo France"),
        basis=(
            "The GeoSAS service, which the adapter reads, links the Etalab open licence "
            "in its own collection description and its catalogue record states 'Usage "
            "libre sous réserve des mentions obligatoires ... Source : Météo France'. "
            "data.gouv.fr lists the same SIM quotidienne dataset, published by "
            "Meteo-France, under the 'Licence Ouverte / Open Licence version 2.0'."
        ),
        hosts=("api.geosas.fr",),
        licence_pages=(
            "https://geosas.fr/geonetwork/apps/api/records/4ee133fa-d4cb-44d8-b708-46946573ba5f",
            "https://api.geosas.fr/edr/collections/safran-isba?f=json",
            "https://www.data.gouv.fr/datasets/donnees-changement-climatique-sim-quotidienne",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://api.geosas.fr/edr/collections/safran-isba?f=json",
            "https://geosas.fr/geonetwork/apps/api/records/4ee133fa-d4cb-44d8-b708-46946573ba5f",
            "https://www.data.gouv.fr/datasets/donnees-changement-climatique-sim-quotidienne",
        ),
        coverage=(
            "Metropolitan France, on the SAFRAN grid. The service CRS is IGNF:LAMBE "
            "(Lambert II extended); the adapter asks for EPSG:2154."
        ),
        resolution="Daily values on a regular 8 km grid (0.072 degrees).",
        period="From 1958-08-01. The service reported an end of 2026-09-17 on 2026-10-09.",
        update=(
            "data.gouv.fr: twice a month for the last four years and daily over a rolling 60 days."
        ),
        authentication="None: the adapter sends no key and the service metadata asks for none.",
        limits="No limit stated in the service metadata.",
        cache=(
            CacheLayout(
                folder="data/<variable>",
                pattern="*_sim2_*.nc",
                format="NetCDF",
                note=(
                    "<record>_sim2_<bbox hash>_<start>_<end>.nc, with the dates as "
                    "YYYYMMDD, in the folder of each of the nine variables SIM2 backs "
                    "(etp, humidity, precipitation, radiation, recharge, runoff, "
                    "soil_moisture, temperature, wind). A variable with components "
                    "writes one file per component, such as precipitation_liquid. "
                    + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    SourceEntry(
        slug="shom",
        publisher="SHOM",
        licence=_etalab("Source: Shom, REFMAR sea level observations"),
        basis=(
            "Shom publishes the two REFMAR datasets (the RONIM tide gauges and the "
            "partner tide gauges) on data.gouv.fr under the 'Licence Ouverte / Open "
            "Licence version 2.0'; the service lists gauges of exactly these two networks. "
            "The data.shom.fr support page calls the access to the observations free."
        ),
        hosts=("services.data.shom.fr",),
        licence_pages=(
            "https://www.data.gouv.fr/datasets/reseaux-de-reference-des-observations-maregraphiques-refmar-maregraphes-ronim",
            "https://www.data.gouv.fr/datasets/reseaux-de-reference-des-observations-maregraphiques-refmar-maregraphes-partenaires",
        ),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://services.data.shom.fr/support/en/services/refmar",
            "https://services.data.shom.fr/maregraphie/service/tidegauges",
        ),
        coverage=(
            "The tide gauges of the REFMAR network on the French coasts: 176 gauges "
            "listed by the service on 2026-10-09, 51 of the RONIM network, 124 of REFMAR "
            "partners and one without a network."
        ),
        resolution="Hourly validated sea level, which the adapter asks for with a 60 minute interval.",
        authentication="None: the adapter sends no key.",
        limits="Download by stream is limited to 31 days per request; the adapter chunks by 31 days.",
        cache=(
            CacheLayout(
                folder="data/oceanic",
                pattern="sealevel_shom_*.csv",
                format="CSV",
                note="sealevel_shom_<gauge id>_<start>_<end>_H.csv, one per gauge and period.",
            ),
        ),
    ),
    SourceEntry(
        slug="explore2",
        publisher="Meteo-France, distributed via DRIAS (Explore2-Climat)",
        licence=_etalab("Source: DRIAS, Explore2-Climat"),
        basis=(
            "The DRIAS terms of use state: 'Les données mises à disposition sur les "
            "portails DRIAS-climat et DRIAS-Eau sont couvertes par la licence Etalab', "
            "and link the Etalab v2.0 text. Météo-France publishes and hosts the portal. "
            "The user supplies the file; a licence written in its sidecar overrides this one."
        ),
        licence_pages=("https://www.drias-climat.fr/accompagnement/conditions",),
        licence_checked=LICENCES_CHECKED,
        facts_pages=(
            "https://www.drias-climat.fr/accompagnement/sections/354",
            "https://www.drias-climat.fr/accompagnement/legalnotices",
        ),
        coverage="Metropolitan France.",
        resolution=(
            "Daily values (the reader sets the frequency to D) on an 8 km grid in "
            "EPSG:27572, bias-corrected on the SAFRAN analysis with the ADAMONT and "
            "CDF-t methods. The reader resamples to a regular 8 km grid in the model CRS."
        ),
        period="1976 to 2100 (historical simulations and projections).",
        authentication=(
            "None by HydroModPy: it reads a local file and contacts no host. The DRIAS "
            "portal shows a login form; whether the download needs an account was not "
            "established."
        ),
        cache=(
            CacheLayout(
                folder="data/<variable>",
                pattern="*_explore2_*.nc",
                format="NetCDF",
                note=(
                    "<variable>_explore2_<bbox hash>_<start>_<end>.nc in the folders "
                    "precipitation and etp. The source file stays where the user keeps it. "
                    + _WORKSPACE_NOTE
                ),
            ),
        ),
    ),
    _undetermined(
        "file",
        None,
        "A file the user supplied. Its licence is the user's to declare, in the "
        "'license' key of its sidecar.",
    ),
    _undetermined(
        "url",
        None,
        "A remote file downloaded by URL. Its licence is declared by the user in "
        "the 'license' key of the section or sidecar.",
    ),
    _undetermined(
        "land_cover",
        None,
        "A land cover raster the user supplied, turned into a curve number with the GCN250 "
        "table (Jaafar et al. 2019, CC BY 4.0). The licence of the raster is the user's to "
        "declare in the 'license' key of its sidecar.",
    ),
    _undetermined(
        "constant",
        None,
        "A value generated from the configuration. Its terms are the author's to choose.",
    ),
    _undetermined(
        "synthetic",
        None,
        "A series generated from the configuration. Its terms are the author's to choose.",
    ),
)


def _index(entries: Iterable[SourceEntry]) -> Mapping[str, SourceEntry]:
    table: dict[str, SourceEntry] = {}
    for entry in entries:
        if entry.slug in table:
            raise ValueError(f"source slug {entry.slug!r} is declared twice")
        table[entry.slug] = entry
    return MappingProxyType(table)


SOURCES: Mapping[str, SourceEntry] = _index(_ENTRIES)
"""Every known slug, mapped to its entry."""


def source_entry(slug: str | None) -> SourceEntry | None:
    """Return the entry of *slug*, or ``None`` when it is not known here."""
    if not slug:
        return None
    return SOURCES.get(str(slug).strip())


def licence_for_source(slug: str | None) -> Licence:
    """Return the licence of *slug*. An unknown slug is undetermined."""
    entry = source_entry(slug)
    return entry.licence if entry is not None else UNDETERMINED


def is_determined(spdx: str | None) -> bool:
    """Whether *spdx* names a licence someone actually stated."""
    return bool(spdx) and str(spdx).strip() != UNDETERMINED_LICENSE


def sidecar_path(path: Path) -> Path:
    """Return the sidecar path of *path* (``foo.tif`` -> ``foo.tif.json``)."""
    return path.with_name(path.name + SIDECAR_SUFFIX)


def licence_from_sidecar(payload: Mapping[str, object]) -> Licence:
    """Return the licence a sidecar payload states.

    A ``license`` key naming a real licence wins: the user may declare it for
    a file they supplied. Otherwise the ``source`` slug is looked up here, so
    a sidecar written before this registry existed still counts.
    """
    declared = payload.get("license")
    if isinstance(declared, str) and is_determined(declared):
        entry = source_entry(str(payload.get("source") or ""))
        if entry is not None and entry.licence.spdx == declared.strip():
            return entry.licence
        return Licence(spdx=declared.strip(), confidence="declared")
    return licence_for_source(str(payload.get("source") or ""))


def _read_sidecar(path: Path) -> Licence:
    target = sidecar_path(path)
    if not target.is_file():
        return UNDETERMINED
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UNDETERMINED
    if not isinstance(payload, dict):
        return UNDETERMINED
    return licence_from_sidecar(payload)


def sidecar_source(path: Path | str) -> str | None:
    """Return the source slug the sidecar of a file names, or None without a readable one.

    A sidecar written by a pre-release names the user provider ``custom``; the
    ``sidecar`` migration reads it as ``file``, the same way
    :func:`hydromodpy.data.provenance.sidecars.load_sidecar` does, so a
    sealed copy of a pre-release replays as the run that wrote it.
    """
    target = sidecar_path(Path(path))
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    source = payload.get("source") if isinstance(payload, dict) else None
    if source == "custom":
        source = "file"
    return str(source) if source else None


def _is_sidecar(path: Path) -> bool:
    return (
        path.name.endswith(SIDECAR_SUFFIX)
        and path.with_name(path.name[: -len(SIDECAR_SUFFIX)]).exists()
    )


def input_licence(path: Path | str) -> Licence:
    """Return the licence of one input file or directory, from its sidecars.

    A file without a sidecar is undetermined. A directory is the roll-up of
    every file in it, so one file without a sidecar makes it undetermined.
    """
    target = Path(path)
    if target.is_file():
        return _read_sidecar(target)
    if not target.is_dir():
        return UNDETERMINED
    members = [
        _read_sidecar(item)
        for item in sorted(target.rglob("*"))
        if item.is_file() and not _is_sidecar(item)
    ]
    if not members:
        return UNDETERMINED
    rollup = roll_up_licences(members)
    if not is_determined(rollup.expression) or not rollup.redistributable:
        return UNDETERMINED
    return Licence(
        spdx=rollup.expression,
        share_alike=rollup.share_alike,
        confidence=rollup.confidence,
        attribution="; ".join(rollup.attribution) or None,
    )


def derived_licence(licences: Iterable[Licence]) -> str:
    """Return the SPDX expression a run may state, from the licences of its inputs.

    No input, or one undetermined input, gives ``LicenseRef-undetermined``:
    a run cannot promise more than its least known input allows.
    """
    members = tuple(licences)
    if not members:
        return UNDETERMINED_LICENSE
    rollup = roll_up_licences(members)
    if not rollup.redistributable:
        return UNDETERMINED_LICENSE
    return rollup.expression


def declared_source_tokens(config_text: str) -> tuple[str, ...]:
    """Return ``source@<section>_<source>`` for each ``[[data.<section>.sources]]`` of a config.

    *config_text* is the ``config.toml`` a run sealed. The label of the run reads these
    tokens, so a bug of one source declasses only the runs that declared it. The text
    is read as TOML alone, whatever grammar wrote it, so ``results`` needs no
    ``config``. Each token comes once, in the order of the file.
    """
    data = tomllib.loads(config_text).get("data")
    tokens = []
    for section, table in data.items() if isinstance(data, Mapping) else ():
        sources = table.get("sources") if isinstance(table, Mapping) else None
        for entry in sources if isinstance(sources, list) else ():
            slug = entry.get("source") if isinstance(entry, Mapping) else None
            if isinstance(slug, str) and slug:
                tokens.append(f"source@{section}_{slug}")
    return tuple(dict.fromkeys(tokens))


__all__ = [
    "COPERNICUS_LICENCE_ID",
    "LICENCES_CHECKED",
    "SIDECAR_SUFFIX",
    "SOURCES",
    "UNDETERMINED",
    "CacheLayout",
    "Confidence",
    "InputState",
    "Licence",
    "LicenceRollup",
    "SourceEntry",
    "declared_source_tokens",
    "derived_licence",
    "input_licence",
    "is_determined",
    "licence_for_source",
    "licence_from_sidecar",
    "roll_up_licences",
    "sidecar_path",
    "sidecar_source",
    "source_entry",
]
