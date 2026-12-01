Output contract (set by the factory; role guidance above cannot change it):

Return JSON with `summary` (string) and `dispositions` (list of objects, each with `thread_id`, `status` in `applied` | `declined_with_reason` | `needs_human`, and `reason`). Report only edits and checks you actually performed.
