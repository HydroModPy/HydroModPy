# Figures

A figure is a function of a run, a calibration session or a campaign. Ask for one under
{toml}`figures.draw`, with `hmp figure <run> <name>`, or in a script with
`hmp.figures.<name>(run)`, which returns a matplotlib figure. `interactive_map`, `interactive_series`
and `map_3d` give a page to save as HTML instead. The options of a figure are the keys of its table.

```{hmp-registry} FIGURES
```
