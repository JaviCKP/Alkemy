with open("src/synthdb/generation/engine.py", "r") as f:
    lines = f.readlines()

new_lines = []
for i, line in enumerate(lines):
    if "if compiled.rules:" in line and "states[column_name] = rng.getstate()" in lines[i+1]:
        # We already added the comment in previous run
        pass
    if "if compiled.rules:" in line and "states[candidate_name] = rng.getstate()" in lines[i+1]:
        new_lines.append("            # Performance: only capture random state if needed for rules\n")
        new_lines.append(line)
    else:
        new_lines.append(line)

with open("src/synthdb/generation/engine.py", "w") as f:
    f.writelines(new_lines)
