# What to test

A test earns its place by failing when behaviour someone relies on breaks.
The project's own instructions (CLAUDE.md, AGENTS.md) win where they differ.

- **No behaviour, no new test.** A change that only touches styling, markup,
  class names, icons, copy, comments or docs has nothing to fail first.
  Don't invent a test to satisfy the cycle: start it with
  `init_feature(kind="refactor")`, which needs no RED and still completes
  the feature, or make it in REFACTOR when a feature is already open. Run
  the existing tests, and say in the report that it has no new test and why.
  Instructions that call the feature a chore win over this.
- **Never assert the look**: CSS text, class names, pixel values, template
  names or exact wording. Pin wording only when a program reads it (a
  parser, an agent, a script, JSON); otherwise assert the key facts.
- **Test through what the user or caller meets**: the response, the stored
  data, the visible text, a role or a `data-*` hook.
- **Don't read source, template, style or config files as text** to test
  behaviour. Source scans are only for security and policy guards.
- **Removed code** gets at most one test: the route answers 404, or the
  action now does nothing. No "the function or file is gone" tests.
- **No tests of trivial declarations**: labels, help text, defaults, or that
  an object can be created. Test the rule that uses them.
- **One test per behaviour.** Extend or update the test that already covers
  it instead of adding a near copy.

## When a review asks for a test

A review asks for a missing test only for:

- the main path of a new or changed behaviour,
- a refusal or error that a person can meet,
- a real bug the change fixes,
- a rare case where a mistake loses or corrupts data, leaks a secret, lets
  someone in who should not be, or moves money.

It doesn't ask for a test of a behaviour already tested at another level,
unless this level can break it in its own way. It still reports existing tests
that were weakened, skipped or deleted without the intended change calling for
it, and new tests that only check styling or wording. A bug in a rare case is
still a `bugs` finding: only requests for tests are limited.
