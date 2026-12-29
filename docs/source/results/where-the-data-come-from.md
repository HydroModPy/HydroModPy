# Where the data come from

A result is no better than its inputs. This page names the data HydroModPy can read, who produces
them and how fine they are, so that you can judge a result. The keys that declare them are in
{doc}`/reference/parameters/index`, and every source is listed in {doc}`/reference/data-sources`.

A source is a file of yours, a URL or a public service that HydroModPy downloads from and keeps in
a cache. Example 04 reads only files of the project.

| Data | Producer of the public sources | Form and fineness |
|---|---|---|
| Relief | IGN, BD ALTI at 25 m or RGE ALTI at 1 or 5 m | Regular grid |
| Geology | BRGM, map at 1:1 000 000 or 1:50 000 | Polygons |
| Mapped streams | BD Topage, EU-Hydro (Copernicus), OpenStreetMap | Lines |
| Discharge, groundwater levels, stream flow state, water quality | {term}`Hub'Eau` | Series at stations |
| Rain, evapotranspiration and other climate variables | Météo-France, the {term}`SIM2` reanalysis | 8 km grid |
| Climate projections | Explore2 | 8 km grid |
| Sea level | SHOM tide gauges, or a constant | Series |
| Land cover for the soil reservoir | IGN OCS GE, ESA WorldCover | Raster or polygons |

## A DEM conditioned elsewhere

A DEM you give may already be filled or breached. Say so with
{toml}`data.dem.sources.state` set to `conditioned`, the default being `raw`. HydroModPy then does
no conditioning of its own and still computes the flow directions and the accumulation. A cell with
no lower neighbour gets no direction, so the catchment may stop there.

## Fineness matters

The model is no finer than the inputs that control a result. Rain on an 8 km grid covers a
catchment of 65 km² with a few points, and example 04 uses one series for all of it. The relief
sets where water leaves, and a map is read at the cell size of the model ({term}`resolution`). A
geological map at 1:50 000 does not tell the conductivity of one field. A mapped stream network has
a positional error, which the score takes into account only if you declare it
({doc}`network-metrics`).

## Licences

The public sources declare their licence when they download, and it travels with the file in its
companion file in the cache. A URL source takes the licence you write in its `license` key, for
instance {toml}`data.hydrography.sources.license`. The licence of a local file of yours is unknown until
you write it in {toml}`study.input_licenses`.

Each run lists its inputs in `provenance.json`, with the licence of the ones a data source brought.
The lockfile writes an unknown licence as undetermined. Undetermined does not mean forbidden. It
means that nobody recorded the terms, so read the terms of the producer before you reuse or share
the data. It also keeps the file out of an archive ({doc}`can-i-check-what-was-run`). This
page is no legal advice. Cite the producer of the data a result relies on.
