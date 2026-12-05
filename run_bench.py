import subprocess, os

env = dict(os.environ)
env["STRATA_API_KEY"] = "sk-strata-9SQ-b0C1W8hoa0wnwlFE2TijOf1nXGgg"

cmd = ["python3", "strata_tok_s.py", "--timeout", "60", "--max-tokens", "64"]
with open("bench4.log", "w") as log:
    p = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT,
                       env=env, timeout=90)
print("exit:", p.returncode)
print(open("bench4.log").read())
