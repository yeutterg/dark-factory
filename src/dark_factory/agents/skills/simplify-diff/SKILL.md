# Simplify, document, and commit cleanly

Before finishing an implementation diff against `base_commit`:

1. **Simplification pass (aim for net less code):**
   - Remove overdefensive validations already enforced ahead of time or that produce acceptable errors downstream.
   - Inline small one-time-use helpers and replace overly generalized abstractions with direct code.
   - Remove redundant or low-value tests.
   - Never remove trust-boundary/security validations or tests bound to approved acceptance criteria.
   - If no simplification is needed, leave the code alone and say so.

2. **API and inline documentation pass:**
   - Verify all new or changed public names follow the repository language's idioms.
   - Write inline docs on public APIs and tricky invariants as if for public developer documentation: clear, readable, and concise.
   - Avoid em-dashes, semicolon chains, filler, and jargon.

3. **Incremental, reviewable commits:**
   - Group verified changes into logical commits on top of `base_commit` (not tiny noise, not one mega-commit).
   - Give every commit a descriptive title and a short bulleted executive summary at the top in plain English (ELI5, no jargon).
