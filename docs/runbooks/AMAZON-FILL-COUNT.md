# Which fields Amazon fills (`ops catalog-fields`)

V2 week 2: T01 built the command, T02 runs it. It looks up a few search words on Amazon with one
connected brand account and prints how many of the found products have each field filled. Research
then uses only the fields that are really there.

Not yet run on a real account, and the `gcloud` step below not yet tried. Correct this page after
the first run.

## What it does and does not do

- Every call to Amazon is a GET. A request of any other kind is refused before it is sent.
- It prints counts and field names (`attributes.list_price: 3 of 10`). It never prints a search
  word, title, price, product number, SKU or seller id, and it stores no answer. The job log is the
  only copy of the counts.
- The first line says how many calls are planned and the most it can send. The calls share the
  account's own rate limits with the running jobs.
- It uses the stored access token as it is. The account does not change. The audit log gets its
  usual row that the token was used.

## Before

1. The owner's yes for this account.
2. The brand's slug, and the connection check:

   ```bash
   scripts/deploy/gcp/deploy.sh prod amazon-check --slug <slug> --staff-email <you>
   ```

   Read its log with the command it prints at the end. Find the line
   `amazon check: tenant <brand id> account <account id>` and keep the id after the word `account`,
   not the brand id. `account -` means that no Amazon account is connected: stop and connect it
   first.
   This step also leaves the job `aimos-amazon-check` on the current image, with the identity and
   the secrets the count needs.

## Run

Run it once for each clothing type, with two search words each, so each type gets its own table.
One word reads its first 5 products, so two words read up to 10. A run takes 1 to 4 words, at most
20 products. Use everyday words, no brand name: Google Cloud keeps the arguments of a run. A word
must not hold an apostrophe or a `|`: they break the command below.

This runs the same job once with other arguments. The job itself does not change.

```bash
gcloud run jobs execute aimos-amazon-check --region=asia-south1 --project=<project> --wait \
  --args='^|^-m|app.cli|ops|catalog-fields|--tenant-slug=<slug>|--account=<account id>|--word=oversized t shirt|--word=cotton t shirt|--confirm'
```

`--asin=<product>` counts a known product, and `--sku=<seller SKU>` counts one of the account's own
listings (its status, photos and price fields). Each can be given more than once.

Two words are up to 23 calls, never more than 33, in about a minute (worked out from the rate
limits, not measured).

## Read the result

`--wait` prints the name of the execution. The table is longer than 100 lines, so ask for more:

```bash
gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="aimos-amazon-check" AND labels."run.googleapis.com/execution_name"="<execution>"' \
  --project=<project> --freshness=1h --limit=2000 --order=asc --format='value(textPayload)'
```

| Line | What it says |
|---|---|
| `products found: 9` | Fewer than 10 when two words find the same product. Add a word if T02 needs more. `not known` means that no search was answered. |
| `attributes. ...` | Facts such as fabric, colour and fit |
| `images. ...` | Photos |
| `relationships. ...` | The product family |
| `CompetitivePricing. ...`, `Summary. ...`, `Offers. ...` | Prices |
| `maximum retail price, the three fields apart:` | `maximum_retail_price`, `list_price`, and `ListPrice` in the offers, one line each |

A field that is not in the table was filled for none of the products that answered. Names go 3 levels
deep (5 for prices): a deeper part is not listed, its parent is. The three MRP lines are always
there, also at 0. A search can find a parent product, which has no price of its own, so the price
counts can be a little low.

Copy only the counts into the T02 result. Run it again a day later. This command cannot say if a
photo link stayed the same, because it prints no link: T02 checks that another way.

## Exit codes

| Exit | What it says | What to do |
|---|---|---|
| 0 | Every read answered. "Nothing to count, try other words." is also 0. | |
| 1 | A read failed, or the cap stopped the run | The first line of each block says how many answered: their counts are still good. One product with no price answer is enough for exit 1. `PermissionDenied` on every line: the token may have run out. The regular token job renews it, then run again. Still there: a role is missing, and `amazon-check` shows it. |
| 2 | Bad arguments | Read the message. Nothing was opened. |
| 3 | `This brand has no connected Amazon account with that id.` | Check the id, or connect Amazon. No call was sent. |
| 4 | No such brand | Check the slug |

There is nothing to undo.
