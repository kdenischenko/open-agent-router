# Route by the kind of a task and a per-job reasoning effort

- Status: accepted
- Date: 2026-12-27

## Context

The tier (`cheap`, `standard`, `strong`) says how hard a task is. It does not say what kind of work it
is, and two tasks of one tier can need different strengths: a game screen or a dashboard needs a model
that is good at interface work, a comparison of options needs one that reasons well. The tier also
ties the reasoning effort to the route's model variant, although the same model can be asked for more
or less effort on a single job.

The job history shows the gap without being able to measure it: 87 jobs of game and interface
projects ran through the gateway, but nothing recorded their kind, so no comparison by kind was
possible.

## Decision

1. **Vocabulary.** A task has a domain: `code`, `interface`, `text`, `analysis` or `other`. `other`
   marks that the vocabulary is lacking; a growing share of `other` is the signal to extend it.
2. **Strengths.** Each route has a strength for each domain.
3. **A domain may lift the tier.** A job whose domain has no suitable route in its own tier runs one
   tier up. The result matters more than the price: on an unsuitable model the same work can need
   several rounds of rework.
4. **Reasoning effort is a parameter of a job.** A caller asks for `low`, `medium`, `high` or `max`;
   the gateway maps the value to the selected harness for that one run and records what it sent.
5. **The gateway determines the domain itself.** It comes from the caller's declaration or from the
   task-profile extractors behind a confidence floor. A word match is not a source, and a caller that
   submits a job without a declaration gets the same routing.
6. **Strengths come from public information** — benchmarks, leaderboards, reviews and articles —
   not from hand-written configuration and not from the gateway's own ratings alone.

## Alternatives considered

- Strengths edited by hand in the configuration. Rejected: a table of models has to be maintained by
  hand and goes stale with every model change.
- Effort as a route variant, one route per effort level. Rejected: effort is a property of one call,
  not of a route.
- The domain declared by callers and left empty when they do not. Rejected: the gateway must be
  self-sufficient instead of relying on every agent that submits jobs to add the declaration.
- Strengths measured from the gateway's own ratings only. Rejected as the single source: about 13
  rated interface jobs a week take a long time to cover every route, and a rating mixes the model with
  the task.

## Consequences

- A requested effort that the selected harness cannot receive is not sent. The run continues at the
  route or harness default, and the attempt records the reason.
- OpenCode receives a requested effort only as a variant that its model catalog lists; ZCode has no
  `medium` counterpart.
- The domain, its source, confidence and reason are observation fields: route selection, scoring and
  tier classification do not read them until strengths and the tier lift are in place.
- The domain is resolved when a job is read, from the stored extractor rows, so the confidence floor
  can be changed without rewriting the job store.
