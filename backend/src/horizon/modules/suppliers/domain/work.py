"""The names of the module's work in `core.due_work`, which the triggers of the tables write (migration 7b2e9f4c6a18).
Each tenant has one row of each kind."""

ACCESS_KIND = "supplier-access"  # accounts to make, to mail and to delete; the workflow's type and the kind of its id
COPIES_KIND = "supplier-copies"  # copies to prepare, and the numbers of old ones to delete
ALL = "all"  # the `item_id` of both
