# Lab 4: Argo CD with Helm

- **Cost:** free. The Kubernetes cluster runs in Docker on your laptop.
- **Time:** about 4 hours
- **You need:** Docker with 4 CPUs and 6 GB of memory, git,
  [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation),
  [kubectl](https://kubernetes.io/docs/tasks/tools/), [Helm](https://helm.sh/docs/intro/install/),
  and free ports 3300 and 8443
- **Last checked:** not yet

## What you will build

A Helm chart, deployed to a dev and a prod environment by Argo CD. You never deploy from your
terminal: you push to git, and Argo CD makes the cluster match. This is called **GitOps**.

```text
 git push -> git server (Gitea, in the cluster) <- Argo CD -> hello-dev   (syncs by itself)
                                                          \-> hello-prod  (waits for a person)
```

## Setup

```sh
./setup.sh
kubectl config use-context kind-argocd-lab
```

[`setup.sh`](setup.sh) makes a cluster, installs Argo CD and a small git server, and prepares a
git repository in `.lab/hello`. It takes about 5 minutes.

Open the git server and Argo CD, each in a terminal of its own, and leave them running:

```sh
kubectl -n git port-forward service/gitea 3300:3000
```

```sh
kubectl -n argocd port-forward service/argocd-server 8443:443
```

Push the chart:

```sh
git -C .lab/hello push -u origin main
```

Open <https://localhost:8443> (the browser warns about the certificate, which Argo CD made
itself). Log in as `admin` with the password that this prints:

```sh
kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' | base64 -d
```

## Steps

### 1. Read the chart

| File | What it holds |
| --- | --- |
| [`chart/values.yaml`](chart/values.yaml) | Defaults |
| [`chart/values-dev.yaml`](chart/values-dev.yaml), [`chart/values-prod.yaml`](chart/values-prod.yaml) | Only what differs per environment |
| [`chart/templates/`](chart/templates/) | A Deployment, a Service and a ConfigMap with the page |

Render it without a cluster, and compare the two environments:

```sh
helm lint chart
helm template hello-dev chart -f chart/values-dev.yaml > .lab/dev.yaml
helm template hello-prod chart -f chart/values-prod.yaml > .lab/prod.yaml
diff .lab/dev.yaml .lab/prod.yaml
```

Find `checksum/config` in the Deployment. Pods do not restart when a ConfigMap changes. This
annotation changes with the page, and that does restart them.

### 2. Hand it to Argo CD

```sh
kubectl apply -f argocd/
kubectl -n argocd get applications
```

`hello-dev` becomes `Synced` and `Healthy` by itself. `hello-prod` stays `OutOfSync`: it has no
`automated` sync policy. In the web page, open it, look at **Diff**, then press **Sync**.

See the result:

```sh
kubectl -n hello-dev exec deployment/hello-dev -- wget -qO- http://127.0.0.1:8080
kubectl -n hello-prod get pods
```

### 3. Change the cluster by hand

```sh
kubectl -n hello-dev scale deployment/hello-dev --replicas=3
kubectl -n hello-dev get deployment hello-dev --watch
```

Argo CD sets it back to 1 within seconds (`selfHeal`). Stop watching with Ctrl+C. Do the same in
prod: there it only shows `OutOfSync`. Sync prod again to undo it.

### 4. Release a change

Edit the message in `.lab/hello/chart/values-dev.yaml`, then:

```sh
git -C .lab/hello commit -am "Change the dev message"
git -C .lab/hello push
```

Argo CD looks at git every few minutes. Press **Refresh** on `hello-dev` to make it look now. To
promote the change, put the same message in `values-prod.yaml`, push, and sync prod.

### 5. Release something broken

Add this to `.lab/hello/chart/values-dev.yaml`, commit, push and refresh:

```yaml
image:
  tag: does-not-exist
```

```sh
kubectl -n hello-dev get pods
```

The new pod shows `ImagePullBackOff`, but the old one still answers: Kubernetes keeps it until
the new one is ready.

### 6. Go back

```sh
git -C .lab/hello revert --no-edit HEAD
git -C .lab/hello push
```

Refresh, and dev is healthy again. `kubectl rollout undo` would not last: git would still hold
the broken version, and Argo CD would deploy it again.

## Check the result

| Command | Expected |
| --- | --- |
| `kubectl -n argocd get applications` | Both `Synced` and `Healthy` |
| `kubectl -n hello-dev get pods` | 1 pod, `Running` |
| `kubectl -n hello-prod get pods` | 2 pods, `Running` |
| `git -C .lab/hello log --oneline` | Every release, and the revert |

## Clean up

Stop both port-forwards with Ctrl+C, then:

```sh
kind delete cluster --name argocd-lab
rm -rf .lab
```

## Try it yourself

1. Add an Ingress or a HorizontalPodAutoscaler to the chart, switched off by default in
   `values.yaml`.
2. Replace the two files in `argocd/` with one `ApplicationSet`.
3. Delete the ConfigMap template from git. What does `prune` do in dev, and what happens in prod?

## Interview questions

1. **What is GitOps?** Git holds the wanted state, and a controller in the cluster pulls it and
   corrects differences. Reviews, history and rollback come from git, and CI needs no access to
   the cluster.
2. **What is the difference between `Synced` and `Healthy`?** Synced: the cluster matches git.
   Healthy: the resources work. The broken release was synced but not healthy.
3. **How do you roll back with Argo CD?** Revert the commit. With automated sync, undoing it in
   the cluster does not last.
4. **What does Helm add to plain YAML?** Templates, values per environment, versioned packages
   and shared charts. Argo CD renders the chart itself, so `helm list` shows nothing.
5. **Why do dev and prod sync in different ways here?** Dev should be fast. In prod a person
   chooses the moment. Other ways to control prod: a pull request per environment, or sync windows.
