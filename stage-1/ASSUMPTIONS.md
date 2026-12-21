# Assumptions

- The token request accepts either `{"role":"feed"|"scanner","token":...,"day":...}`, `{"feed":true|"<token>","day":...}`, `{"scanner":true|"<token>","day":...}` or `{"team_id":"...","token":...,"day":...}`. The result uses `role` for feed and scanner replacements, and `team_id` for team replacements.
- The export document carries an internal `format` marker and full state; an import accepts only that marker and shape.
- Version ordering for stage 1 is plain numeric semantic ordering.

- /_test/import validates the export document strictly (required top-level fields/types) and returns 422 alidation_failed for malformed/invalid import bodies; the probe import is rolled back before applying.
