# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to the actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                  |
| -------------------------- | -------------------- | ---------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue  |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent  |
| `ready-for-human`          | `ready-for-human`    | Requires human implementation            |
| `wontfix`                  | `wontfix`            | Will not be actioned                     |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table.

## Wayfinder labels

The `/wayfinder` skill also uses these five issue labels to mark the map and the type of each child ticket:

| Label                   | Use                                                          |
| ----------------------- | ------------------------------------------------------------ |
| `wayfinder:map`         | The map issue that holds Notes / Decisions so far / Fog      |
| `wayfinder:research`    | Child ticket for research                                    |
| `wayfinder:prototype`   | Child ticket for a prototype                                 |
| `wayfinder:grilling`    | Child ticket for an open decision / discussion               |
| `wayfinder:task`        | Child ticket for an implementation task                      |

Apply only the labels the skill's workflow calls for; do not force additional labels.
