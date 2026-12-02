# Habit tracker CLI

A command line tool to track daily habits.

- `add <name>` creates a habit. Duplicate names fail with exit code 1.
- `done <name> [--date YYYY-MM-DD]` marks a habit done for a day (today by default). Marking twice is fine.
- `streak <name>` prints the current streak in days.
- `list` prints every habit with its streak, one per line, sorted by name.
- `export` prints all data as JSON.
- Data lives in a local file under $DATA_DIR (default ./data).
