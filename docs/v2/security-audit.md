# SEC-01: security audit and prod config review

Tech-lead doc task SEC-01 (M1, P0). Done when the report has findings, fixes and rotated secrets,
the repos are private (or the owner records otherwise), no Critical is open, and Ashish signs it off.

| | |
|---|---|
| Backend part | Yash: prod config, GCP, IAM, CORS, secrets, gitleaks on the backend. Done. |
| Tech-lead part | Ashish: contract, sign-in, roles, brand isolation and input limits. Done for the code up to 22 Dec 2026. |
| Status | **Signed off on 22 Dec 2026**, with the open items below. |

## Public summary

- No committed secret was found in the backend history (gitleaks, full history), so no secret
  needed rotating.
- No Critical finding is open.
- The detailed findings and their fixes are kept in a private record shared with the owner and
  the tech lead, because this repository is public. They are not published here until fixed.
- Tech-lead part: the Week 1 to Week 3 code was reviewed on 18 Dec. One high and one low finding
  were fixed and released (#266, #270). The code merged after that, up to #274, was reviewed on
  22 Dec with no finding.
- Both reviews read the code with automated help. Neither is a penetration test.
- The repositories are public by the owner's decision.

## Open items

| Item | Who |
|---|---|
| Branch protection on `main` is off in the backend and web repositories | Owner |
| Production went live before this sign-off; the founder is to be told | Ashish |
| Alert email and Slack channel are not set | Owner |

## Sign-off

| Role | Name | Date | Decision |
|---|---|---|---|
| Tech lead | Ashish | 2026-12-22 | Approved. Approval stated by Yash on Ashish's behalf |
| Owner | Yash | 2026-12-22 | Approved |
