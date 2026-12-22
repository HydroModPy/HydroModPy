# Errors

Every refusal is an exception of `hydromodpy.errors` with a stable code, printed as one line,
`HMPY.E101: ...`. The class says who has to act. A script catches the base class `HmpError` and
reads `err.code`. The command line leaves with the exit status of the table.

```{hmp-registry} CODES
```
