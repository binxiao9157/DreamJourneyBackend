-- migration:owner_truth_echo_selection_count
-- Only accepted evidence creates citation rows. Keep pre-verification retrieval
-- cardinality independent; older answers do not have an observable count.
ALTER TABLE owner_truth.answers
    ADD COLUMN selected_count INTEGER CHECK (selected_count >= 0);
