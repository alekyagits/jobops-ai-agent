# Lab 5: Selenium and Postman

- **Cost:** free. The app and the browser run in Docker on your laptop. Postman's free plan is
  enough, and the command-line steps need no account.
- **Time:** about 3 hours
- **You need:** Docker, Python 3.12 or newer, the
  [Postman app](https://www.postman.com/downloads/) for step 4, and free ports 4444, 7900 and
  8005
- **Last checked:** not yet

## What you will build

Two sets of tests for the [sample app](../sample-app/): Selenium tests that use the page like a
person, and Postman tests that call its API. Both run from the command line, so a pipeline such
as the one from lab 3 can run them.

```text
 pytest -> Selenium -> Chromium in Docker -> web page \
                                                       notes app
 Postman / Newman ---------------------------> API    /
```

## Setup

```sh
docker compose up -d --wait
python3 -m venv .lab/venv
.lab/venv/bin/pip install -r browser/requirements.txt
```

Open the app at <http://localhost:8005> and try it. The browser that the tests use is at
<http://localhost:7900>: press **Connect** to watch it work.

## Steps

### 1. Run the browser tests

```sh
.lab/venv/bin/pytest browser -v
```

Keep <http://localhost:7900> open while they run.

### 2. Read them

| File | What it holds |
| --- | --- |
| [`browser/test_notes.py`](browser/test_notes.py) | What a person does, in words |
| [`browser/notes_page.py`](browser/notes_page.py) | How: the **page object**, with every selector |
| [`browser/conftest.py`](browser/conftest.py) | Fixtures that start and close the browser |

Three habits keep these tests reliable:

- **Page object.** If the page changes, you fix one file and not every test.
- **Explicit waits.** The page loads notes after it opens. The tests wait for a condition, never
  for a fixed time with `sleep`.
- **Own data.** Each test makes a note with a unique text, so tests do not disturb each other.

### 3. Make one fail

In `notes_page.py`, change `"error"` to `"errors"` and run the tests again. Read the message: it
names the element that was not found. Put it back.

Then add a test of your own: text such as `<b>bold</b>` must show as typed, not as bold text.

### 4. Use Postman

Import both `notes.postman_collection.json` and `laptop.postman_environment.json` from
[`postman/`](postman/), pick the environment **Lab (from this computer)**, and send the requests
from top to bottom. Open **Scripts** to see the tests.

- **Add a note** saves the new id in a variable, and the later requests use it.
- **Refuse an empty note** and **Deleting again finds nothing** check errors. Many bugs hide
  there, so test more than the good path.
- The address is in the environment, so the same collection can test another server.

### 5. Run the same collection without Postman

```sh
docker compose run --rm newman
```

Newman runs a collection from the command line and exits with an error if a test fails. That is
what makes a pipeline stop.

### 6. Compare the two

Both suites check the empty note. The API test takes milliseconds and points at the server. The
browser test is slower, but only it shows that the person sees the message. Keep many API tests
and a few browser tests for the most important paths.

## Check the result

| Command | Expected |
| --- | --- |
| `.lab/venv/bin/pytest browser` | `4 passed` (5 with your own test) |
| `docker compose run --rm newman` | 6 requests, 0 failed |
| `echo $?` straight after it | `0` |

## Clean up

```sh
docker compose --profile tools down --volumes
rm -rf .lab
```

## Try it yourself

1. Save a screenshot when a browser test fails, with a pytest hook in `conftest.py`.
2. Run the browser tests in Firefox too, by making the `driver` fixture run once per browser.
3. Add both suites to the Jenkins pipeline from lab 3.

## Interview questions

1. **What is the page object pattern?** A class holds a page's selectors and actions, and tests
   use its methods. A change to the page is then fixed in one place.
2. **How do you deal with flaky browser tests?** Wait for conditions and not for a fixed time,
   give each test its own data, use stable selectors, and find the cause before adding retries.
3. **What is the difference between implicit and explicit waits?** Implicit: one time limit for
   every search. Explicit: wait for one condition. Mixing them gives waits that are hard to
   predict.
4. **How do you pass data between Postman requests?** Save it from a response with
   `pm.collectionVariables.set` and use `{{name}}` later. Environments hold what differs per
   server; keep secrets out of exported files.
5. **Which tests would you write for the browser, and which for the API?** Rules and error cases
   at the API, where tests are fast. A few main paths in the browser. Mention the test pyramid.
