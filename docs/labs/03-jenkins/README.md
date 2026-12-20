# Lab 3: Jenkins

- **Cost:** free. Jenkins and the git server run in Docker on your laptop.
- **Time:** about 3 hours
- **You need:** Docker, git, and free ports 8088 and 9418
- **Last checked:** not yet

## What you will build

A Jenkins server that is set up from files, with a pipeline for the [sample app](../sample-app/).
When you push a commit, Jenkins tests the app, packages it, and starts the package to see that
it works. You then break a test and watch the pipeline stop.

```text
 git push -> git server <- Jenkins looks every minute -> Test -> Package -> Smoke test
```

## Setup

```sh
./setup.sh
docker compose --env-file .lab/jenkins.env up -d --build
git -C .lab/notes-app push -u origin main
```

[`setup.sh`](setup.sh) generates the admin password and makes a git repository in
`.lab/notes-app` with the app and the [`Jenkinsfile`](Jenkinsfile). Git ignores `.lab/`. The
first build of the image downloads the plugins and takes a few minutes.

Open <http://localhost:8088> and log in as `admin`. The password is in this file:

```sh
cat .lab/jenkins.env
```

## Steps

### 1. See how Jenkins is set up

Nobody clicked through a set-up wizard. Three files did the work:

| File | What it holds |
| --- | --- |
| [`jenkins/Dockerfile`](jenkins/Dockerfile) | The Jenkins version, Python, and the plugins |
| [`jenkins/plugins.txt`](jenkins/plugins.txt) | The plugin list |
| [`jenkins/jenkins.yaml`](jenkins/jenkins.yaml) | Users, permissions and the `notes-app` job (Configuration as Code) |

If this server is lost, the same files build it again. Two shortcuts are fine on a laptop but
not at work: builds run on the Jenkins server itself, where a team would use separate
**agents**, and the git server has no login.

### 2. Read the pipeline

Open the [`Jenkinsfile`](Jenkinsfile). It lives in the app's repository, so a change to the
pipeline is reviewed like a change to the code.

- `stages` run in order, and a failed stage stops the rest.
- `post { always { junit ... } }` publishes the test report even when tests fail.
- `archiveArtifacts` keeps the package, so you can download exactly what was tested.
- The smoke test unpacks and runs the **package**, not the files in the workspace.

### 3. Run it

Open **notes-app** and press **Build Now**. Then look at the stages, the **Tests** page, the
console output and the package under **Build Artifacts**.

The first build has to be started by hand: Jenkins learns about the `pollSCM` trigger by reading
the Jenkinsfile.

### 4. Break it

In `.lab/notes-app/app.py`, change `{"status": "ok"}` to `{"status": "broken"}`. Then:

```sh
cd .lab/notes-app
git commit -am "Break the health check"
git push
cd ../..
```

Within a minute, build 2 starts by itself. **Test** fails, the later stages are skipped, and
there is no package. Find the failing test on the **Tests** page.

### 5. Fix it with a revert

```sh
git -C .lab/notes-app revert --no-edit HEAD
git -C .lab/notes-app push
```

Build 3 is green again. The history shows what happened, which a force-push would hide.

### 6. Add a stage

Add a `Lint` stage before `Test` that runs `python3 -m py_compile app.py test_app.py`. Commit
and push it from `.lab/notes-app`, and check that the new stage shows up.

## Check the result

| Look at | Expected |
| --- | --- |
| Build 1 | Green, 5 tests passed, `notes-app-1.tar.gz` archived |
| Build 2 | Red in **Test**; **Package** and **Smoke test** skipped; started by an SCM change |
| Build 3 | Green |
| <http://localhost:8088> in a private window | Asks for a login |

## Clean up

```sh
docker compose --env-file .lab/jenkins.env down --volumes --rmi local
rm -rf .lab
```

## Try it yourself

1. Add a `Deploy` stage that waits for a person to approve it (`input`) and runs only on `main`.
2. Store a secret in Jenkins credentials, use it with `withCredentials`, and check that the
   console hides it.
3. Run the tests on two Python versions at the same time with `matrix` or `parallel`.

## Interview questions

1. **What is the difference between a declarative and a scripted pipeline?** Declarative has a
   fixed structure (`stages`, `post`, `options`) that Jenkins checks first. Scripted is free
   Groovy: more flexible, harder to read.
2. **Why keep the Jenkinsfile in the repository?** It is reviewed and versioned with the code,
   and an old branch still builds with its own pipeline.
3. **Polling or webhooks: which would you choose?** Webhooks start builds at once and waste no
   requests, but the git server must reach Jenkins. Polling works when it cannot, as in this lab.
4. **Why should builds not run on the Jenkins server?** A build could read Jenkins's secrets or
   use up its resources. Agents keep builds apart and let you add capacity.
5. **How would you rebuild a lost Jenkins server?** From the image, the plugin list and
   Configuration as Code, with the pipelines in git. Build history and credentials need a backup.
