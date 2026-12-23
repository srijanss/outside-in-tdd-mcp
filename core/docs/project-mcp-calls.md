# project-mcp calls

These apply only when the project has project-mcp. Its tools may first need
loading with ToolSearch.

## Before the first test

Call `find_symbol` for the code the feature changes, then `get_tests_for` with
the full dotted name it returned, to find existing tests to extend.

## Before changing shared code

Before changing a function, class, model or serializer used elsewhere, call
`get_dependents` with its full dotted name, to see what else could break.

## Before the external review

Call `get_dependents` for each existing shared symbol whose behaviour or
signature the change altered, to catch a missed caller. New symbols and private
helpers need none.

## For every call

- Use the full dotted name. A short name can wrongly return "none found".
- "None found" is not proof, and a list can be incomplete: confirm with `grep`,
  because imports through another module are missed.
- Skip the step when project-mcp is not available, fails, or the change has no
  such symbol (styling, copy, configuration). Never stop or wait for it.
