-- Retention of forecast runs and frozen plans (issue #463, 02-data-platform §4.4): the retention identity, the only one
-- that deletes, also empties the tables of the grid and of a plan's edits.

GRANT ALTER DELETE ON ${database}.forecast_series TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.plan_edits TO ${database}_retention;
GRANT ALTER DELETE ON ${database}.plan_folds TO ${database}_retention;
