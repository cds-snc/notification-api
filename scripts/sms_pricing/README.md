# International SMS rates

International SMS is billed at `fragments × multiplier × long code rate`. The multiplier for each
country prefix lives in the `international_sms_rates` table, versioned by `valid_from`. Nightly billing
uses the multiplier in effect at the start of each billing day.

- `international_sms_rates.csv`: the current multiplier for every prefix, the ISO codes used to
  look up its AWS price, and the country names. This is the file to check when auditing a rate;
  `git log -p` on it is the rate history. `tests/test_international_sms_rates_snapshot.py` fails if
  it disagrees with the multipliers the migrations insert into the database, so never edit one
  without the other.
- `update_international_sms_rates.py`: recalculates the multipliers from
  [AWS's published SMS prices](https://s3.amazonaws.com/aws-messaging-pricing-information/TextMessageOutbound/prices.json).

## How multipliers are calculated

```
multiplier = ceil(destination price / Canadian long code price)
```

- Destination price is `internationalPrice` if AWS lists one, otherwise `domesticPrice + carrierFee`.
- The Canadian long code price is Canada's `domesticPrice + carrierFee`.
- Prefixes shared by several countries (for example +7) use the most expensive country.
- Prefix `1` is always `1`.

## Updating rates

The `Update international SMS rates` workflow runs this weekly and opens a PR when a multiplier changes.
To run it locally:

```bash
python scripts/sms_pricing/update_international_sms_rates.py --summary-file /tmp/summary.md
```

If anything changed, it updates the CSV, adds a migration that inserts the new multipliers with
`valid_from` set to the first of next month (override with `--valid-from`), and writes a summary.

## Adding a country

The list of supported prefixes comes from `notifications_utils`. When utils adds a prefix,
`tests/test_international_sms_rates_snapshot.py` fails until you add a row for it to the CSV
(with its ISO codes) and a migration that inserts its multiplier.
