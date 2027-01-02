# Architecture, section 7: Deployment

This page is section 7 of [the architecture](00-README.md), in the order of the arc42 template. It answers which machine each piece runs on, what crosses each machine's edge, and how the four environments are kept apart.

## Contents

- [Where it runs](#where-it-runs)
  - [Rule 1: the pin names the release](#rule-1-the-pin-names-the-release)
  - [Rule 2: nothing the platform must keep lives only on the VM](#rule-2-nothing-the-platform-must-keep-lives-only-on-the-vm)
  - [Rule 3: the broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store)
  - [Rule 4: the kill switch and the hard caps are blobs](#rule-4-the-kill-switch-and-the-hard-caps-are-blobs)
  - [Rule 5: the runtime's credential does only what the rules need](#rule-5-the-runtimes-credential-does-only-what-the-rules-need)
  - [Rule 6: a rollback is a pin to an earlier digest](#rule-6-a-rollback-is-a-pin-to-an-earlier-digest)
  - [Rule 7: systemd keeps every process running, up to a limit](#rule-7-systemd-keeps-every-process-running-up-to-a-limit)
    - [Whether the host's files should follow the pin](#whether-the-hosts-files-should-follow-the-pin)
  - [Rule 8: the runtime has a VM of its own](#rule-8-the-runtime-has-a-vm-of-its-own)
  - [Rule 9: a replacement VM's supervisor reads the run's plan](#rule-9-a-replacement-vms-supervisor-reads-the-runs-plan)
  - [Rule 10: the release is one container image](#rule-10-the-release-is-one-container-image)
  - [Rule 11: an environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms)
  - [Four environments](#four-environments)

## Where it runs

Losing a VM costs the platform nothing it must keep. The VM keeps no state that matters, and the storage is S3, so everything the platform must keep sits in the runtime's bucket. An Auto Scaling group replaces a lost VM by starting a new one on the release the run uses, as [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) says.

The deployment diagram below shows which machine each piece runs on and what crosses the machine's edge. It draws one environment, shadow, paper or live. Shadow and paper each have one VM in slice 1, which runs only in the hours it has work, as [The hours each VM runs](#the-hours-each-vm-runs) says. Live gets one once it is built. Each scales out to a cluster of three and has a bucket and roles of its own, as `### Four environments` says.

The figure below is a C4 deployment diagram.

```mermaid
flowchart TB
    subgraph host["One environment's VM, holding no state"]
        subgraph sched["Scheduler"]
            timer["systemd timer"]
            pathu["systemd path unit"]
        end
        docker["Docker daemon<br/>pulls the pinned image"]
        wd["Host watchdog"]
        onf["OnFailure handler"]
        fwd["Forwarder<br/>pages each runtime unit's alarm line"]
        subgraph ctrs["Two containers per component, and one supervisor per deployment until the plan's lease is built"]
            sup["Supervisor<br/>writes the plan, sets deadlines"]
            data["Data"]
            alpha["Alpha model"]
            risk["Risk model"]
            cost["Cost model"]
            pc["Portfolio construction"]
            execw["Execution<br/>the only reader of the broker key"]
            mon["Monitoring"]
        end
        
        creds[("Memory-backed storage<br/>a credential, an error and a heartbeat<br/>directory per container, and the release file")]
        mirror[("Local lake mirror<br/>the partitions the strategies need")]
        timer -->|"starts the supervisor before the session"| sup
        pathu -->|"starts the workers once the supervisor<br/>has finished its hold and stored the plan"| ctrs
        timer -->|"stops every container after the run's end"| ctrs
        docker --> ctrs
        wd -.->|"kills a container whose heartbeat stops"| ctrs
        wd -. "kernel file change events" .-> creds

        
        creds -. "each container mounts only its own credentials" .-> ctrs
        mirror --> data
    end
    asg["Auto Scaling group"]
    registry["GitHub's container registry<br/>holds the image by digest,<br/>and the VM verifies its provenance"]
    mlvm["marketlake's VM<br/>capture daemon"]
    lake[("marketlake's bucket")]
        events["EventBridge<br/>a rule per reader and key ending,<br/>generated from the input table"]
    queues[("SQS<br/>a queue per component")]
    bucket[("That environment's S3 bucket<br/>run blobs, journal entries, heartbeats,<br/>leases, kill switch, hard caps, overrides, releases, halts")]
    secrets["Secret store<br/>that environment's broker key,<br/>none in shadow"]
    broker["Broker API<br/>paper or live"]
    beat["Heartbeat service"]
    alerts["Alert channel"]
    cw["CloudWatch alarms<br/>session-ready, promotion and live drill checks"]
    sns["SNS topic, one per account,<br/>with an email subscription"]
    person["Owner or operator<br/>the ithildin tool, off the VM"]

    asg -->|"replaces the VM when it is lost"| host
    registry --> docker
    mlvm --> lake
    lake -->|"the data worker downloads, then checks the checksum"| mirror
        ctrs <-->|"create-only writes, reads"| bucket
    bucket -->|"an event per write"| events
    events --> queues
    queues -->|"long polling"| ctrs
    secrets -. "execution's credential only" .-> execw
    execw <--> broker
    mon --> beat
    mon --> alerts
    onf -->|"alarms when a unit gives up"| alerts
    ctrs -.->|"alarm lines in the host's journal"| fwd
    fwd -->|"one page per cause"| alerts
    beat --> alerts
    cw -->|"EventBridge route"| alerts
    cw -->|"promotion and live drill checks only"| sns
    sns -->|"email"| alerts
        person <-->|"reads status, clears halts, writes overrides,<br/>uses the kill switch"| bucket
```

The figure draws slice 1, where the environment has one VM, separate from marketlake's. Each container runs as its own unit and its own user. Every container but monitoring writes its alarm as one line to the host's journal, and the forwarder, one per host and an entry point of the same image, pages each line a runtime unit wrote, as [Alarms of the alert channel](../halts-and-drills.md#alarms-of-the-alert-channel) says. So no worker holds the push topic's address. The forwarder trusts the unit the journal records for each line, so it needs four things of the units [#202](https://github.com/l3a0/ithildin-runtime/issues/202) builds.

1. Each runtime unit is named `ithildin-<component>[@<instance>].service`. A line from a unit named otherwise pages nothing.
2. Each container's standard error reaches the journal under its own unit, through the unit's own standard output or error, which is the only route the forwarder reads. [#202](https://github.com/l3a0/ithildin-runtime/issues/202) arranges it.
3. A journal directory the forwarder reads from a mount is mounted read-only, and its state directory is written by its own user alone. Monitoring's user reads the forwarder's marker of a refused push and its count of pages a day there, through the forwarder's group, which holds monitoring's user and no other, and a read-only mount into monitoring's container. The directory is the forwarder's to write and its group's to enter, and the cursor stays the forwarder's alone.
4. The host's watchdog reads the forwarder's heartbeat file as it reads each worker's.

Monitoring needs one more thing of those units: only monitoring's user writes its own state directory, and what that directory keeps outlives a restart of monitoring's container and not a reboot, which a memory-backed host directory mounted into the container gives.

Once the environment scales out, each of three VMs across availability zones runs these pieces, and three of each container and supervisor are spread across the three VMs, as [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) says.

Eleven rules hold the deployment to the premise and the hard limits.

### Rule 1: the pin names the release

**The pin names the release.** Each environment's VM runs the release its pin names. The owner's merge to `main` moves shadow's pin, the promotion job moves paper's, and only the owner moves live's, as `### Four environments` says. So the code that traded is always known.

The release also pins boto3, from a version whose botocore, [1.35.69](https://raw.githubusercontent.com/boto/botocore/1.35.69/CHANGELOG.rst) or later, sends both S3's refuse-if-it-exists condition and `If-Match` on a write.

### Rule 2: nothing the platform must keep lives only on the VM

**Nothing the platform must keep lives only on the VM.** Every blob a run writes and every journal entry is created in the runtime's bucket before anything relies on it. The VM's working directory holds only error output, heartbeat files, the local release file and the files the host's stop handler writes, and none of it is kept.

The journal is one of the three things the premise says cannot be recovered, so losing the VM must not take it. Captured bars, another of the three, live in marketlake, which backs up its own lake.

### Rule 3: the broker key lives in a secret store

**The broker key lives in a secret store, and only execution can read it.**

#### How the VM keeps other users from the key

- The execution worker runs as a Unix user of its own, started by a systemd unit with that user, never by a process that keeps root.
- Only root can reach the VM's instance metadata service, because any process that can reach that service can fetch the VM's credentials. The provisioning step runs as root, so no other user needs it. A firewall rule matched on the process's owner enforces that across reboots, and a rule on Docker's bridges keeps every container from it.
- Each VM has no inbound port, and Docker listens on its Unix socket alone. Outbound, the data, execution and monitoring containers ask the two [time servers](03-context-and-scope.md#the-time-servers) on UDP 123 and need DNS for the public one. AWS's [security groups](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html) and [network ACLs](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-network-acls.html) filter neither the link-local time server nor Amazon's DNS, so only the public server's traffic passes them. On shadow, the security group of `infra/modules/vm/vm.tf`, which `infra/shadow/vm.tf` calls, lets out HTTPS and UDP 123 alone, to any address. No rule pins the public server's address, because AWS moves it, so a rule naming today's addresses would cut the VM off from the server once AWS moves them. Every principal but the owner's role is refused sending a remote command or opening a remote session, in every account, as [What guards the key inside each environment's account](#what-guards-the-key-inside-each-environments-account) says. On shadow and paper the owner's role alone opens a Session Manager session on the VM, for the host's runbook and the drills run from inside a container. The VM runs the Session Manager agent that Canonical's image carries, and the VM's role holds only the agent's own calls.
- At boot the provisioning step writes each worker user a credential file only that user can read, never carried in the VM's start-up data, and writes it again every 15 minutes.
- Only the execution user's credential can read the secret store's broker path.

#### How execution holds the key, and the drill that tries every route to it

Execution reads the key from the store into its own memory, never into its environment, which other processes and child processes can see, and never into a file. It is a broker key with no withdrawal or transfer permission, which is hard limit 5.

A read that fails halts that decision under the row The broker key cannot be read, with the error's code alone, such as `AccessDeniedException`, and never the store's text, which names the account's ARN, or any part of the value. Paper's VM lets port 443 out to any address, so Alpaca needs no firewall or allow-list change. The price is that every container on paper's VM can reach Alpaca, so the key's isolation rests on IAM and on the host. Only root reaches the instance metadata service, and each worker user has its own credential file, as [What the provisioning step writes, and in what order](#what-the-provisioning-step-writes-and-in-what-order) says. Root on paper's VM can still reach the key, because the VM's role may assume execution's role to write that file.

[The drill on the broker key](../halts-and-drills.md#drills-with-no-alarm) on [#11](https://github.com/l3a0/ithildin-runtime/issues/11) tries each route to the key.

#### Where the key is stored, and why marketlake cannot reach it

The store is the one marketlake uses, AWS Systems Manager Parameter Store, holding the key as a `SecureString` parameter encrypted under KMS. The runtime sits outside marketlake's AWS account, in an account per environment. So each environment's broker key sits in that environment's own account, under the account's AWS managed `aws/ssm` key.

No marketlake role can reach it, because a role acts in another account only where that account grants it, and no runtime account grants one.

#### What guards the key inside each environment's account

Inside each environment's account four controls hold.

1. **Only the execution user reads the key.** A grant of `ssm:GetParameter` on the key's parameter goes to the execution user's credential alone. The key is one `SecureString`, `/ithildin/<environment>/broker/key`, holding the key id and the secret as JSON, `{"key_id": ..., "secret_key": ...}`, so the grant and the drills name one parameter. On paper, execution reads it each time it builds the broker, which is at recover and at send of each decision, at the read after the close, at each pass of a pulled kill switch, at each pass of execution's sync thread between decisions, and at each probe of the broker's breaker, at most once each 60 seconds while it is open, so a key rotated between sessions needs no restart. The Live step decides how live reads its key. Each read makes at most two tries, and each try waits at most 2 seconds to connect and 2 seconds for each next part of the answer, so a store that sends nothing gives up in about 4 seconds. The timeout bounds each wait for the next bytes rather than the whole read, so a store that answers slowly can hold a build longer. [Keep the order path isolated](../design.md#keep-the-order-path-isolated) states what an unanswered read costs. The bootstrap module's `broker_key_read` input, set on paper and off on shadow, grants it, and gives execution's role alone a narrower refusal in place of the one below: it refuses `ssm:GetParameters` and `ssm:GetParameterHistory` on the broker path, and `ssm:GetParameter` on every parameter but the key.

   - Every other role the bootstrap module makes, the other workers' and the deploy roles, refuses `ssm:GetParameter`, `ssm:GetParameters` and `ssm:GetParameterHistory` on the broker path, `/ithildin/<environment>/broker/`.
   - Those roles also refuse `ssm:GetParametersByPath` on every path, because a recursive read of a parent path returns every parameter below it.
   - On every path under `/ithildin/`, every principal but the owner refuses `ssm:PutParameter`, `ssm:DeleteParameter`, `ssm:DeleteParameters`, `ssm:LabelParameterVersion`, `ssm:UnlabelParameterVersion`, `ssm:AddTagsToResource` and `ssm:RemoveTagsFromResource`, because a rewritten ping address silences a dead-man check and a rewritten alias points execution at another broker account.
2. **Service control policies bind each runtime account.** The accounts are members of one AWS organization, under a management account that holds nothing else, so a service control policy binds every principal in a runtime account, its root user included, as AWS's [service control policies page](https://docs.aws.amazon.com/organizations/latest/userguide/orgs_manage_policies_scps.html) says.

   `infra/organization/<environment>.json` holds each account's policy on the broker key, which [#479](https://github.com/l3a0/ithildin-runtime/issues/479) built. Each statement spares a principal by its `aws:PrincipalArn` alone, a key IAM's simulator fills in itself, so the key-read drill sees the policy as a real call does. Execution's role is named as `arn:aws:iam::*:role/ithildin-<environment>-execution`, so no file holds an account id. That stays exact, because IAM refuses a second role of one name in one account whatever its path, a role at another path does not match, and a service control policy binds only its own account. The policy refuses these seven things.

   1. Reading the broker path, `/ithildin/*/broker/*`, to every principal but that environment's execution role. The owner's role is refused too, and rotates the key with `ssm:PutParameter`, which needs no read. The path names no account, so a principal of one runtime account is also refused a read of another account's key.
   2. Reading by path, `ssm:GetParametersByPath`, on every path, to every principal, because a recursive read of `/` returns the key.
   3. Writing, deleting, labelling, tagging or sharing a parameter under `/ithildin/` to every principal but the owner's role, because a rewritten alias points execution at another broker account, and a parameter shared with another account answers that account's principals, which this policy does not bind.
   4. Every IAM write on the roles that could act as execution, on the owner's role, on the environment's managed policies and on the GitHub OIDC provider, to every principal but the owner's role. The roles are execution's role, the VM's role and its instance profile, and the apply, deploy, VM change, promotion and drift roles. The owner's role is spared every statement that refuses a write, a pass, a session or a change to the VM, so a principal that could rewrite its trust could take its place. A write covers a role's creation at that name and path, so nobody but the owner can create one of those roles that does not exist yet. A role of the same name at another path gets nothing from the policy, and would make the owner's creation fail with `EntityAlreadyExists`. A write also covers a new default version of a managed policy, such as shadow's apply role's VM grants. The drift role is among them because it reads every root's state, and a drift role rewritten to write would reach what an apply writes. It is each account's plan credential, so no separate plan role joins.
   5. Passing the VM's role to every principal but the owner's role and the VM change credential: shadow's apply role, and paper's VM change role.
   6. Two lists of actions that would change what the VM runs. The file names each action, and `tests/test_service_control_policies.py` checks each one.
      - To every principal but the owner's role: a remote command, session, association, maintenance window or instance-connect key, creating or rewriting any Systems Manager document, Session Manager's session document among them, and any action of Elastic Disaster Recovery or Application Migration Service.
      - To every principal but the owner's role and the VM change credential: a change to a launch template, the group's template or a refresh, an image, an instance's attributes or metadata options, a volume attached or detached, a tag added or removed on any EC2 resource, at its creation too, and every launch, whether by `RunInstances`, a fleet or a Spot request.

      Several of these shut routes that run through AWS's own service-linked roles, which no service control policy binds. Auto Scaling's role may read every parameter, so a launch template whose image resolves from the broker path would have it read the key. Systems Manager's role runs a maintenance window's task that names no role of its own. The recovery and migration services' roles stop an instance, swap its volumes and start it again, on an instance whose tags allow it.
   7. Leaving the organization, to every principal.

   Shadow's and paper's accounts are to hold a second policy, `infra/organization/protected-stores/<environment>.json`, once the owner attaches it as [Attach the protected stores' policy](../what-a-person-runs.md#attach-the-protected-stores-policy) says. It refuses changes to the runtime bucket's journal, controls and settings, as [Rule 5: the runtime's credential does only what the rules need](#rule-5-the-runtimes-credential-does-only-what-the-rules-need) says. The bucket's own policy refuses a delete of a journal or run version to the owner's role too, so a delete there needs the owner to change that policy first, which CloudTrail records. The two stay apart, so a change to the buckets' guards never rewrites the key's, and an account holds up to ten such policies.

   The owner attaches each file from the management account by hand, as [Attach each account's service control policy](../what-a-person-runs.md#attach-each-accounts-service-control-policy) says for the broker key's and [Attach the protected stores' policy](../what-a-person-runs.md#attach-the-protected-stores-policy) for the protected stores'. OpenTofu would need a state bucket there, and the management account holds nothing else. The price is that no plan shows what an update changes, so the owner's steps read the attached policy back and compare it with the file before and after. A second price is that the owner's role is spared every statement that refuses a write, a pass, a session or a change to the VM, because the owner applies the bootstrap, opens sessions on the VM and changes it by hand. So a session holding the owner's login can still reach the key by four routes, each ending in execution's role.

   1. Rewrite the trust policy of execution's role or of the VM's role, then assume execution's role, through the VM's role where needed.
   2. Run code on the VM, by a session, a command, an association, a maintenance window task or an instance-connect key, where root reads the VM role's credentials from the metadata service, then assume execution's role.
   3. Change what the VM boots, by its user data, its root volume, or a new launch template version and a refresh, or launch an instance under the VM's instance profile from an image of its choosing, or give a running instance that profile or the VM's role, then do the same from it.
   4. Merge a change to paper's VM and let `infra.yml`'s `tofu apply (paper VM)` job boot it under the VM change credential, as soon as it merges, with no approval, because the `paper-vm` GitHub environment names no reviewer, in a change that starts an instance holding the VM's role, such as one that raises paper's VM group above a capacity of 0, as [#487](https://github.com/l3a0/ithildin-runtime/issues/487) does, or launches an instance from its template, then do the same from the VM it boots. Only rules agents follow stand in the way, and nothing enforces them on that login until the move off it that [#32](https://github.com/l3a0/ithildin-runtime/issues/32) defers.

      - The owner alone merges, as [CLAUDE.md](../../CLAUDE.md#hard-limits)'s hard limits say.
      - No login an agent session holds changes the `paper-vm` environment, such as by letting another branch deploy from it, or bypasses or changes `main`'s ruleset, as [A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault) says.

   A third price is that the routes to act as execution are a list of refusals, and no list can be shown complete. Any AWS service whose own role can change an instance, its disk or its image is another route. Each one found is added to the file with a check in the test. A route nobody has found stays open until someone finds it.

   A fourth price is that nothing yet watches the attached policies. A detach, an update that differs from `main`, or a merge the owner has not applied shows only when the owner reads the policies back. The alarm on a detached or edited policy, proposed below for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), covers the first two, and [#497](https://github.com/l3a0/ithildin-runtime/issues/497) adds a scheduled comparison of each attached policy with `main`.

   With no reviewer on `paper-vm`, the owner's merge is the only step between a change to paper's VM and the machine that can read paper's broker key. A reviewer would add nothing, because the only one available is the login agent sessions also run on. Paper's key trades paper money, and live's VM changes stay behind live's reviewer.

   The refusal stops a mistake, or a compromised package, reading the key directly, and it does not stop a session that sets out to. Closing all four needs the owner's IAM writes, sessions and VM changes, the merge, admin over the `paper-vm` environment and over `main`'s ruleset, moved to an identity that agent sessions do not hold, which is the move off the owner's login that stays deferred. On paper the key moves no money, and whoever creates live's account reads this first.

   The organization's centralized root access removes each member account's root password, so the management account is the one left to guard, and every principal in it is in scope, not only its root user.

   This doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11) that `sts:AssumeRoot` and IAM Identity Center administration there are limited to the owner's identity, behind a hardware key, and that an alarm reads the organization trail for a service control policy detached or edited, a root password created and a permission set assigned.
3. **The parameter lives in us-east-1**, and the owner writes its value by hand through standard input, as marketlake writes its own. No OpenTofu configuration, state or variable ever holds it.
4. **A [drill](../halts-and-drills.md#drills-with-no-alarm)** tries to read the key with every role but execution's and every IAM user.

#### What the separate accounts cost

The price is these accounts.

- Four runtime accounts, test, shadow, paper and live.
- The organization's management account.
- A log-archive account for the organization trail, which no existing account can hold, as [Each environment has an AWS account of its own](#environment-rule-11-each-environment-has-an-aws-account-of-its-own) says.

Each is set up once, with GitHub's deploy roles recreated in each and a read grant from marketlake's account for each environment's data role, as [The runtime has a VM of its own](#rule-8-the-runtime-has-a-vm-of-its-own) says.

The broker key moves out of marketlake's account. marketlake's refusals for the runtime's VM, key and queues, which [l3a0/marketlake#944](https://github.com/l3a0/marketlake/issues/944) held, are no longer on the runtime's path.

### Rule 4: the kill switch and the hard caps are blobs

**The kill switch and the hard caps are blobs.** Each blob's grants say who may create or write it and who may delete it.

#### Who pulls and clears the kill switch

The grants below say who pulls the switch and who clears it.

- **The runtime's credential** can create the switch, which pulls it, and can never delete it.
- **The owner's and the operator's credentials** pull any account's switch.
- **The VM change credential on live** pulls it before it rolls a VM image back, and never clears it, as [What rolls back a VM image that fails after its refresh](#what-rolls-back-a-vm-image-that-fails-after-its-refresh) says.
- Apart from the drill role clearing its own pull, below, only **the owner's credential** clears a live account's switch.
- **The operator's credential** may also clear a paper or shadow account's switch.
- **The approved drill role**, inside a live drill, pulls it and clears only the pull its own run made, and journals both. Only a job behind live's reviewer can assume that role.

Each pull stands in the switch as an entry under its own name, and a clear ends one entry, deleting the switch only where that entry is the last, as [`ithildin switch clear`](../what-a-person-runs.md#ithildin-switch-clear---account-a---name-n---reason-why) says. Every principal above that writes the switch writes that named form. A principal that may write the blob can still drop another's entry by rewriting it, so a later clear by name refuses to delete over a dropped entry. No command clears the switch out of that state yet, which [#554](https://github.com/l3a0/ithildin-runtime/issues/554) carries, so the clear's line says to tell the owner. Only the owner clears the entry `unnamed`, which a switch written by hand reads as.

None of these credentials, apart from the runtime's, sits on the VM. Each environment's bucket policy refuses deletes on the switch's key, and exempts from that refusal only those principals its own rule allows. On the live bucket that is the owner, and the approved drill role for a delete that carries `If-Match` and names no version. A policy cannot compare that header with the tag an earlier create returned, so only the drill job's code holds the role's delete to its own create's tag, and the drill's pull carries its run's id and its UTC time so no other pull shares that tag.

Pulling the switch needs no deploy.

#### Who may create and delete a fired loss stop or a strategy's off switch

**Table:** Who may create and who may delete a fired loss stop's blob and a strategy's off switch

| Blob | Who may create it | Who may delete it |
| --- | --- | --- |
| A fired loss stop's blob, which takes the same grants as the switch | Execution's role, which may never delete it | The principals who may clear the switch, the owner alone on live, never the approved drill role, and the operator too on shadow and paper |
| A strategy's off switch, which sits beside a fired loss stop's blob | Any person's credential, which may also write a new version over one that stands, on the tag it read, as a pull rewrites the switch | The principals who may clear the switch, the owner alone on live, never the approved drill role, and the operator too on shadow and paper |

#### Who may write the hard caps and the releases

The hard caps blob can be written or deleted only by the owner's credential. An explicit refusal in the bucket's policy for every other principal enforces that, because raising a cap raises a capital limit, which hard limit 1 keeps for the owner. Copying an older version back counts as a write, so the same refusal covers it. Only the owner's credential may write `accounts/<account>/releases/`, under the same refusal, and no principal deletes a release's version, so the owner revokes one with a plain delete.

### Rule 5: the runtime's credential does only what the rules need

**The runtime's credential does only what the rules need.**

**Table:** What each role may do under each prefix of the runtime's bucket

| Role | Prefix | Allowed action |
| --- | --- | --- |
| The runtime's credential | `runs/`, `journal/` and `sim/` | Create and read, apart from an account's journal entry 1, `journal/<account>/000000000001.json`, which is the account's first-start record and which no runtime role creates |
| The runtime's credential | `leases/` | Read |
| The runtime's credential | The switch and a fired loss stop, `accounts/<account>/switch.json` and `accounts/<account>/stop.json` | Create and read, never delete. Execution's role creates its own account's switch for the pull an order or fill the platform did not send makes, as [The session account check](../design.md#the-session-account-check) says, and the bucket refuses a runtime write without `If-None-Match`, so it never writes over a switch that stands |
| The approved drill role and live's drill job's role | A run's plan and stop under `runs/`, and `leases/accounts/` | Read, for the window's check |
| The VM change credential on live | A run's plan and stop under `runs/` | Read and list, to tell whether a session is open before it rolls a VM image back, and to tell a missing blob from a refused read |
| The drift role | Every prefix | List the keys' names, sizes and times, and read the bucket's settings, never an object |
| The VM change credential on live, before it rolls a VM image back | Each account's switch in its environment, `accounts/<account>/switch.json` | Read and list, and write, which pulls it, as a new version that keeps every entry that stands, only with `If-None-Match` where none stands and otherwise with `If-Match` on the tag it read. Never delete |
| The same credential, then | `journal/` | Read, list, and create the journal entry of its own kill switch pull, only with `If-None-Match` at the next number |
| The approved drill role, on live, in a drill that pulls the switch | The live account's switch, `accounts/<account>/switch.json` | Create, only with `If-None-Match` and a body that carries its run's id and its UTC time. Read, because a drill refuses to start while the switch is already set, and because S3 needs it for a [conditional delete](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-deletes.html). Delete, only with `If-Match` on the tag its own create returned, and never a version. The role holds nothing else in the bucket beyond the window's reads and the journal grant below |
| The same role, in that drill | `journal/` | Read, and create the journal entries of its own pull and its own clear, only with `If-None-Match` at the next number. The drill job's log names journal numbers and hashes only, never an entry's body, because the repository's job logs are public |
| Execution's and monitoring's roles | The hard caps, `accounts/<account>/caps.json` | Read, for recover and for each order's send. Monitoring reads it, with the owner's blobs under `accounts/<account>/releases/`, wherever its daily report builds the book, because a journal that holds an unmatched entry, a fill in dispute or an `outside_fill` has no book without them. On shadow and paper the replay that monitoring's comparison runs reads them too, and checks the caps blob against the SHA-256 each verdict names. The risk and portfolio stages read them as recover stored them and need no read here. The other readers of a field of the blob, such as the release test's readers of `release_needs_blob`, and each role's exact grant are [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s |
| Execution's and monitoring's roles alone among the runtime's roles | The broker's account as execution read it, recover's and the read after the close's `account.json` and `account.attempt-<n>.json`, their `settings.json` and `settings.attempt-<n>.json`, and the send stage's `broker-read-<n>.json` under `runs/` | Read, which narrows the first row's read of `runs/` for these keys. Each holds the broker's own pages, which hold the account's number from [#153](https://github.com/l3a0/ithildin-runtime/issues/153) on, and the settings pages hold the account's configuration and any withdrawal address |
| The runtime's credential | The overrides and `accounts/<account>/releases/` | Read. No runtime role writes `accounts/<account>/releases/` |
| Execution's and monitoring's roles | `accounts/<account>/strategies/` and `accounts/<account>/halts/` | Read and list |
| The role that raises a halt | `accounts/<account>/strategies/<strategy>/halts/` and `accounts/<account>/halts/` | Create, never delete |
| The VM's own role, which only the host's failure handler uses, by `CreateARunsHaltAndItsCapRecords` | A run's halt, `runs/<deployment>/<run>/halt.json`, and its restart cap records, which the handler writes at `runs/<deployment>/<run>/caps/<component>.json`. The grant reads `runs/<deployment>/????-??-??/halt.json` and `runs/<deployment>/????-??-??/caps/*.json`, where `?` and `*` also match `/` | Create, only with `If-None-Match`, never delete |
| The runtime's credential | `heartbeats/` and `restarts/` | Create |
| Monitoring's role alone | `load/`, the claim and sent record of a load page that outlives every run and release, at the rewrite's planning level or past a VM group's deployments | Create, read and list |
| Monitoring's role alone among the runtime's roles | `flags/<deployment>/`, the claim and sent record of each flag's page and of each page on a bad journal checkpoint or a lost entry, which outlive every run, and `runs/<deployment>/<run>/monitoring/pages/`, those of each other page it claims in a run | Create, read and list, which narrows the first row's create and read on `runs/` for this prefix. No grant gives any role a delete of one |
| Monitoring's role alone | `heartbeats/<deployment>/monitoring/` and `heartbeats/<deployment>/supervisor/` | Read and list. Each prefix is created by its own writer's role alone, monitoring's and the supervisor's, which narrows the create on `heartbeats/` above for these two. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds each role's exact grant |
| On shadow and paper, the log shipper's role | The keys ending `.jsonl` under `heartbeats/<deployment>/shipper/`, where it saves the log lines its log group refuses, as [Log lines the store refuses](../design.md#log-lines-the-store-refuses) says | Create, rewrite, read and list, never delete, and no other role of the platform creates, rewrites or reads here. It writes an empty object over a batch it has sent, so it is not one of the runtime's principals, whose writes the bucket refuses without `If-None-Match`. Its own grant refuses it a write with neither that header nor `If-Match`, so a write lands on a batch only while that batch still has the tag the shipper names. That a batch was sent before the shipper empties it rests on the shipper's own code. Only that grant holds it to this prefix, so whoever took the role over could read, forge or blank out saved log lines, and reach nothing else in the bucket. No event rule matches a key ending `.jsonl`, so its writes put no message on any component's queue. A read of a batch that has gone answers 403, because the role may list this prefix alone |
| Execution's role alone among the runtime's roles | `leases/accounts/` | Rewrite, only with `If-Match`, a take on the tag it read and a renewal or a release on the tag its own last write returned. Create with `If-None-Match`, only where an absent lease allows it, as this doc proposes for [#10](https://github.com/l3a0/ithildin-runtime/issues/10). No principal deletes a lease |
| The person who opens a sample, on paper | `accounts/<account>/samples/<registration>/opened.json` | Create once, by `ithildin sample open`. No component's role writes it. The same person creates `<registration>/ended.json` once, by `ithildin sample withdraw`, for an opening the journal never held |
| The supervisor, on paper | `accounts/<account>/samples/` | Read each sample's two records, and create `<registration>/ended.json` once. The promotion role reads the same records and writes neither. The supervisor also ends a sample where monitoring's role stored a record that a release changes its orders, so whoever holds that role can end a sample |
| The owner's role, on shadow and paper | `release/pin.json`, `release/blocked/` and `release/changes/` | Rewrite the pin only with `If-Match`, create a block and a change record with `If-None-Match`, and delete a block on the tag it read, which `ithildin pin set` and `ithildin pin unblock` do. No other role deletes a block. [#647](https://github.com/l3a0/ithildin-runtime/issues/647) gives the operator the same writes without the delete |
| The VM's role | `release/bundle.json` and `release/bundles/` | Read. The host hands each container the pin's answer and the bundle's bytes, so no worker's role reads either |
| The owner's role alone, on shadow and paper | `release/bundle.json`, the strategies' pin, `release/bundles/` and `release/changes/` | Create the pin, or rewrite it only with `If-Match`, and create a bundle and a change record only with `If-None-Match`, which `ithildin bundle set` does |
| The owner's role alone, in test, shadow and paper | The pause on promotion, `release/promotion-pause.json` | Write and delete, which `ithildin promotion pause` and `ithildin promotion resume` do. Only paper's promotion job reads it, by listing its one key |
| The owner's role alone, on every account | The owner's records, under `accounts/<account>/releases/` | Create, and a plain delete, which halts the account where an `outside_fill` names the record. No principal deletes a version |
| The owner's role alone among people, in each environment | A page's sent record, `sent.json` beside a claim under `flags/<deployment>/`, `load/` or `runs/<deployment>/<run>/monitoring/pages/`, which frees a claim monitoring cannot read once a person has paged what it held | Create, only with `If-None-Match`. The reads before it, a list of `runs/<deployment>/`, `flags/<deployment>/` and `load/` and a read of each claim, are the reads of the log and state stores a person's credential already holds. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds the exact grant and the `ithildin` command that carries and journals this write in place of the hand step. No grant gives any role a delete of one. Until that command carries the write, nothing records it. What the bucket refuses on these three prefixes, and how the write is recorded, are [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s to build, as that issue lists |
| Execution's and monitoring's roles | The owner's records | Read |
| The owner's credential on every account, and the operator's on paper and shadow | `leases/accounts/` | Clear an account's lease off the VM, a rewrite with `If-Match` on the tag it read, as [What a person runs](../what-a-person-runs.md#what-a-person-runs) says |
| The supervisor's role alone | `leases/plans/` | Create a plan's lease with `If-None-Match` and rewrite it with `If-Match` on its tag. No role deletes it |
| Every other role | `leases/` | Read at most |
| The runtime's credential | Each of those prefixes | List, without which S3 answers a missing key with "access denied" rather than "no such blob" |
| The owner's credential on every account, and the operator's on paper and shadow, by this doc's proposal for [#11](https://github.com/l3a0/ithildin-runtime/issues/11) | `journal/` | Create, only with `If-None-Match` at the next number. An account's entry 1, its `opening`, is the owner's alone, which `ithildin account open` writes |
| The owner's credential on every account, and the operator's on paper and shadow, by this doc's proposal for [#11](https://github.com/l3a0/ithildin-runtime/issues/11) | `drills/`, each drill's record, which `ithildin drill record` writes | Create, only with `If-None-Match`, read the plan of the session the drill ran in, and list and read that session's supervisor starts under `runs/<deployment>/<YYYY-MM-DD>/starts/`. No role deletes one, and the bucket refuses every principal a rewrite or a delete there |

"The runtime's credential" stands for each component's own role, and each role holds only the rows its component's writes need. Under `runs/` a stage's role creates only its own stage's blobs, and the supervisor's alone creates a run's plan, its halt and its stop, its own start records under `runs/<deployment>/<run>/starts/`, its outcome match records under `runs/<deployment>/<run>/match/`, and the halt it writes at a failed worker's result key or at every result key a halted run leaves. Execution's creates, beside its stages' blobs, each instance's start records under `runs/<deployment>/<run>/execution/instances/` and the check for a lone leg's records under `runs/<deployment>/<run>/execution/lone-legs/`. The one other writer of a run's halt is the host's failure handler, under the VM's own role, which no container holds, and which creates a run's halt and its restart cap records alone, as [What reaching a component's restart cap does](#what-reaching-a-components-restart-cap-does) says. Under `accounts/` it creates a halt in each strategy's halts folder after a stop that left no clean-shutdown record, where the run's halt cannot be stored, in its place, and on a strategy whose request the outcome match found with no recorded outcome. Among the runtime's roles, only execution's, monitoring's and the supervisor's create entries under `journal/`, and only execution's creates under `sim/`. The supervisor's role also creates the journal's checkpoints, under `journal/<account>/checkpoints/`, by the same grant. So a worker other than execution, monitoring and the supervisor, such as data, cannot write a journal entry or another stage's result. People, live's VM change credential and the approved drill role create journal entries too, under the rows that name them. S3 cannot limit what an entry says. So which kinds of entry each person's credential, live's VM change credential and the approved drill role may create, how the journal refuses any other kind, and what journals an operator's pull or switch-off on live are open on [#11](https://github.com/l3a0/ithildin-runtime/issues/11), which also holds each role's exact grant.

A [drill](../halts-and-drills.md#drills-with-no-alarm) checks that. The lease grants are narrower than the rest, as this doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

A second service control policy on shadow's and paper's accounts, `infra/organization/protected-stores/<environment>.json`, is to hold part of this table where no principal inside the account can edit it, once it is attached. It refuses every principal but the owner's role a delete of any object or version in the runtime's bucket, a write or delete by replication, a write of the hard caps, a release blob, an override or a journal's entry 1, and a change to the bucket's settings as the bucket's own policy lists them, its deletion or its creation again. It also refuses them the creation of an access point, because a request through one names the access point rather than the bucket, and a change to the monitoring or supervisor role, whose trust rewritten would hand someone the journal's write. It refuses a write under `journal/` to every principal but the writers this table names there: execution's, monitoring's and the supervisor's roles and the owner's. Each file also spares one role that has no use for it, shadow's apply credential and paper's VM change credential, until [#805](https://github.com/l3a0/ithildin-runtime/issues/805) takes that exemption out of both files. Neither holds a grant on the bucket. So these refusals hold after someone inside the account rewrites the bucket's policy, and they bind a role of the same account that a later change adds to the bucket's list. A service control policy binds only its own account's principals, so a role of another account that the bucket lists, such as paper's promotion role on shadow's bucket for its reads, is bound by the bucket's own policy alone. Every refusal here holds only while the broker key's policy stays attached too, because it alone guards some of the principals these refusals spare, the owner's role among them, and the roles others act through. The entry 1 refusal also reaches a checkpoint numbered 1, `journal/<account>/checkpoints/000000000001.json`, because a wildcard in an S3 resource matches across `/`, so the checkpoints [#842](https://github.com/l3a0/ithildin-runtime/issues/842) builds take no such key. Once [#647](https://github.com/l3a0/ithildin-runtime/issues/647) builds the operator's principal, it joins the journal's writers and the override's refusal, and before it is spared the deletes of the switch, the loss stop and an off switch, those three keys take a refusal of their own, so the operator never gains a version delete, the caps or a release blob. S3 cannot tell a create from an overwrite by its action, so an overwrite by one of the journal's writers still rests on the bucket's refusal of a create-only write without `If-None-Match`. The test account holds none, because its bucket holds only regenerable blobs. [Attach the protected stores' policy](../what-a-person-runs.md#attach-the-protected-stores-policy) attaches it, `tests/test_protected_store_policies.py` judges each statement, and [Drill writing the protected stores](../what-a-person-runs.md#drill-writing-the-protected-stores) shows, before the attach and after it, that each of the journal's writers this table names is let through its journal entries, that each write a role or user's own policies grant on the bucket is let through, and that every other change the file refuses is refused.

#### What the bucket's lifecycle expires, and where log lines go

The bucket's lifecycle expires every key under `heartbeats/` and the noncurrent versions of leases, and nothing else. Log lines go to a log store outside this bucket, each environment's CloudWatch Logs group `/ithildin/<environment>/host`, which the host's log shipper writes, as [#644](https://github.com/l3a0/ithildin-runtime/issues/644) builds it. On shadow and paper, the lines that group refuses wait in this bucket under `heartbeats/<deployment>/shipper/` until the group takes them, as [Log lines the store refuses](../design.md#log-lines-the-store-refuses) says. The rule for `heartbeats/` expires them after 7 days, which is as long as the host's journal keeps a line, so a shorter expiry would also lose unsent log lines.

This describes the runtime's buckets on shadow, paper and live. The test bucket holds only regenerable test blobs, so its lifecycle expires every current version one to two days after it is written and leaves the bucket empty at least three days after the last write, and its policy refuses any retention date more than a day out so the lifecycle can always empty it.

#### Who can change the bucket's settings or delete a version

No credential the runtime holds can delete a version, or change any of these four, and on shadow, paper and live no credential but the owner's can change those four.

1. The bucket's policy.
2. Its versioning.
3. Its lifecycle.
4. Its notification configuration.

On the test bucket the test environment's apply credential may change them too, because `.github/workflows/infra.yml` applies the test bucket's settings after each merge that changes `infra/`.

#### What the bucket's policy refuses, and to whom

The bucket's policy makes the thirteen refusals in this table.

**Table:** What the bucket's policy refuses, by the principal it refuses

| Refused to | What the policy refuses |
| --- | --- |
| The runtime's principals | Any write on the prefixes the table of what each role may do lists that lacks the refuse-if-it-exists condition, and any delete, while a lease may be rewritten with `If-Match` on its current tag, which takes, renews or releases it, or takes it over once expired |
| Every principal, the owner's and the operator's included | Any write on `runs/`, `journal/`, `sim/`, `release/deploys/`, each halts folder, an account's and a strategy's, `accounts/<account>/samples/` and `drills/`, that lacks the refuse-if-it-exists condition, and any delete there, except the owner's plain delete under `runs/`, which hides a record a compromised VM wrote ahead, or one a run's false halt caused, and keeps its version, as [Rule 1: what the bucket's policy refuses](../design.md#rule-1-what-the-buckets-policy-refuses) says |
| Every principal | Any delete under `leases/` |
| The owner's and the operator's principals | Any write under `leases/accounts/` that lacks `If-Match` |
| Any principal that is not one of that environment's own runtime, deploy, promotion, plan, apply or VM change roles, the owner's or the operator's, or on shadow and paper the log shipper's role, or on live the drill job's role and the approved drill role, matched on `aws:PrincipalArn` | Every S3 action on the bucket |
| The operator | Any version delete |
| Every principal but those who may clear the switch | Any delete of an account's switch, `accounts/<account>/switch.json`. On the shadow and paper buckets that leaves the owner and the operator. On the live bucket it leaves the owner, and the approved drill role for a delete that carries `If-Match` and names no version. The policy cannot test which tag the header names, so the drill job's code holds it to the role's own create's tag |
| Every principal but those who may delete a fired loss stop or a strategy's off switch | Any delete of an account's fired loss stop, `accounts/<account>/stop.json`, and of a strategy's off switch, `accounts/<account>/strategies/<strategy>/off.json`. On the live bucket that leaves the owner alone, never the approved drill role. On the shadow and paper buckets it leaves the owner and the operator for both |
| All but the owner | Any write or delete of an account's hard caps, `accounts/<account>/caps.json`, and of its releases under `accounts/<account>/releases/`, a copy of an older version back included, as [Rule 4](#rule-4-the-kill-switch-and-the-hard-caps-are-blobs) says |
| All but the owner | Any write or delete of the strategies' pin, `release/bundle.json`, and of the bundles under `release/bundles/`, because a bundle holds code and nothing but the pin says which code runs |
| Every principal, the owner's included | Any write under `release/bundles/` that lacks the refuse-if-it-exists condition, so a bundle is never written over |
| Every principal, the owner's included | Any version delete of a release blob under `accounts/<account>/releases/`, because a journaled clear or `outside_fill` reads it again at every view. The owner revokes a release with a plain delete, and copies the old version back to undo that |
| All but the owner | Changes to the policy itself |

An explicit refusal in a bucket policy overrides any role's own grant, so a role added later is refused without anyone remembering it.

The table's refusals are written once, in the OpenTofu module `infra/modules/bucket/`, which every environment's bucket is meant to come from, and who each statement names is an input. So the suites that run against the test bucket meet the statements production will use. On the test bucket the test role is the runtime's principal, and the test environment's apply credential may change the policy beside the owner. Four details differ from the text above.

1. The module also refuses changes to the bucket's encryption, replication, ownership and public access block to all but those who may change its settings, because it sets those itself.
2. It refuses a multipart upload on those create-only prefixes at its start rather than at its completion, because a multipart upload's first requests cannot carry `If-None-Match`.
3. It names who may write the hard caps, the releases, the strategies' pin and the bundles as one input, the owner's role on test, shadow and paper, so the test bucket runs those refusals too. It does not yet carry live's limit on the approved drill role's delete of the switch, which the module gains, with whom it names as an input, before live's bucket stores anything. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds that grant.
4. It accepts only the lifecycle rules a runtime bucket may carry: an expiry under `heartbeats/`, an expiry of noncurrent versions under `leases/`, and the abort of an unfinished upload. A bucket policy cannot stop a lifecycle rule, so the module refuses every other rule. Only a bucket whose every blob is regenerable, such as test's, lifts that check, and it must also cap retention at a day so its lifecycle can empty it.

#### How the release uploads each blob

The release writes every blob with one single-part upload, never a multipart one, so each blob is one request checked against one SHA-256, and the policy refuses a multipart start on every create-only prefix, so a stray one never begins there.

### Rule 6: a rollback is a pin to an earlier digest

**A rollback is a pin to an earlier digest.** Every blob carries a format version, and each release writes only formats the release before it can read, so the old release reads what the new one left. The header's map from each strategy to its hash is one of seven exceptions: no release from before it runs a worker, and one that read a map would halt, as [Rule 5](../design.md#rule-5-each-blob-names-what-made-it) says. Data's snapshot file is the second, at every format before the first release that runs a worker in an environment, for the same reason: no such release has run, so no environment holds a snapshot of an earlier format. It is at format 5. Execution's recover files and its send stage's files at format 2, whose broker reads hold the broker's records, and the journal's four kinds for a broker's record and what the platform did not send, with its kind for an order given up as lost, its kind for a takeover of the account's lease with the takeover's stored order list and an absent lease's halt, each at format 1, the loss stop's three kinds, the four kinds of a cancel and its answer, `cancel`, `cancelled`, `cancel_refused` and `cancel_answer`, the two of a cancel by the broker's id, `row_cancel` and `row_cancel_answer`, the kill switch's `switch_done` with the switch's stored order list, and the account's `hold` with the hold's halt blob at format 1, are the third: no release before the one that first builds a broker on shadow, [#207](https://github.com/l3a0/ithildin-runtime/issues/207)'s, built one in any environment outside a backtest over a folder, so no environment held a recover or send file of format 1 or a journal entry of those kinds before it. Shadow's first session under that release writes them, so the window to change those formats without a new version closes then. A pin back past the release that brought them halts on a broker read of format 2 and on any entry of those kinds, and a pin back past [PR #366](https://github.com/l3a0/ithildin-runtime/pull/366) halts on a `cancel` the kill switch journaled while the order was already `CancelSent`, its repeat of a lost cancel. The journal's `pause` kind is the fourth, for the same reason: the release that first writes it is the first that runs a worker in an environment, and a pin back past it halts on a `pause` entry. The fifth is the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351). A pin back past the release of [#351](https://github.com/l3a0/ithildin-runtime/issues/351) halts on any entry the `ithildin` tool wrote, `clear`, `stop_cleared`, `switch_pull`, `switch_clear`, `strategy_off` or `strategy_on`, because that release added `by` to the first two and first reads the other four, so once the tool has written one, that release is the earliest a rollback may target, and a revert of its pull request is no rollback route either. The sixth is the release of [#542](https://github.com/l3a0/ithildin-runtime/issues/542), which first reads `suite` and `suite_end`, the kinds of a contract-suite run the owner starts by hand. A pin back past it halts on either kind, so once paper's journal holds a run, that release is the earliest a rollback of paper may target. The seventh is the supervisor's start record at format 2, which [PR #754](https://github.com/l3a0/ithildin-runtime/pull/754) reads and writes in one release, because the count of unplanned replacements it carries works only once every start writes it. A pin back past that release, while a run that holds one is open, fails closed: its supervisor halts an earlier run's unsettled order at once. A laptop's checkout from before it refuses the journal entry of every write against that run, while `switch pull` and `strategy off` still write their stop. A revert of its pull request is no rollback route either, so a fault in it is fixed forward, as [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) says, with what makes a run open. The VM keeps the session's digest until the session ends and takes the pin at the next one, so nobody needs to reach the VM. A rollback during a session therefore first stops sending, by pulling the kill switch of every account in the environment or by waiting past the cancel cutoff, so nothing is left half sent. Then `ithildin pin set` writes the earlier digest, as [Four environments](#four-environments) says, and the earlier release takes the next session. A switch pulled for the rollback stays set, so no session trades until it is cleared. Its entry, named `rollback`, stays until the next session runs the digest the rollback put in place, an earlier digest or, on shadow, a revert's, and the clear of that name ends that entry alone, so a pull another cause made stays pulled. On paper, a rollback during a session is always a pin and never a revert, as [Roll paper back](../what-a-person-runs.md#roll-paper-back) says. There the owner also pauses promotion before the pin moves, with `ithildin promotion pause`, because a set switch holds no release back. The pause is lifted once a fix has merged and shadow has run it. Where paper may go back to no earlier digest, the fix goes forward while paper stays stopped, as [Bring a fix to a stopped paper account](../what-a-person-runs.md#bring-a-fix-to-a-stopped-paper-account) says. [Roll a release back during a session](../what-a-person-runs.md#roll-a-release-back-during-a-session) gives the steps a person runs.

The kill switch's two named kinds, `switch_pull_named` and `switch_clear_named`, are a limit on rollback. The release of [#535](https://github.com/l3a0/ithildin-runtime/issues/535) is the first that reads them, so once an account's journal holds one, a pin back past that release halts every fold of that journal, which stops trading rather than flattening. [How a pin back is checked and written](#how-a-pin-back-is-checked-and-written) says how `ithildin pin set` refuses such a digest.

The breakers' kind, `breaker_release`, is a limit on rollback by the same rule. The release of [PR #667](https://github.com/l3a0/ithildin-runtime/pull/667) is the first that reads it, and [#511](https://github.com/l3a0/ithildin-runtime/issues/511)'s breakers write it only from a later release. So once an account's journal holds one, a pin back past that release halts every fold of that journal. Paper takes only the digests the promotion job promotes, and the job can skip a digest. So until paper's promotion records hold a digest earlier than the breakers' whose commit holds the merge of [PR #667](https://github.com/l3a0/ithildin-runtime/pull/667), paper has no promoted digest to pin back to past the breakers that reads a journal holding a `breaker_release`, and its only rollback past them is a revert.

The kind by which a person brings a fill the platform did not send into the book, `outside_fill`, is a limit on rollback by the same rule. The release of [PR #876](https://github.com/l3a0/ithildin-runtime/pull/876) is the first that reads it, and `ithildin fill confirm` writes it only once every release still running reads it. So once an account's journal holds one, a pin back past that release halts every fold of that journal.

The kind that plans the close after a broker's trade, `close`, is a limit on rollback by the same rule. The release of [PR #921](https://github.com/l3a0/ithildin-runtime/pull/921) is the first that reads it, and execution's send stage writes it from a later release. So once an account's journal holds one, a pin back past that release halts every fold of that journal.

A registered sample's two kinds, `sample_opened` and `sample_ended`, are limits on rollback by the same rule. The release of [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924) is the first that reads them. It holds no strategy to its registration's limit, though, so once paper's journal holds either kind, `ithildin pin set` asks for the release of [PR #936](https://github.com/l3a0/ithildin-runtime/pull/936), the first with the [retiring check](06-runtime.md#what-ends-a-sample). `ithildin sample open` writes the first kind, once it has checked that every release still running reads it and has that check. The check writes the second. The withdrawal that `ithildin sample withdraw` stores at `ended.json` is a blob and no journal entry, so it limits no rollback. The promotion job and the `ithildin` tool read it, each with the code of its own checkout rather than the release paper's pin names. On the VM the retiring check reads it once a run, to compare the stored records with the journal, and a release that cannot read it pages and halts nothing.

A pin back to a release that reads `close` and does not write it, or a revert of [PR #932](https://github.com/l3a0/ithildin-runtime/pull/932) alone, which writes it, halts no fold, but it leaves a close unfinished. That release plans no further close and sends none of the close's pages, and the strategy stays off with the position it holds. Nobody trades the position by hand at the broker. On shadow and paper it waits for a release that writes `close`, and nothing bounds its loss until then. On live the act is a person's closing order sent through the risk gate, which [#738](https://github.com/l3a0/ithildin-runtime/issues/738) builds before the Live step.

An order given up as lost, the `lost` kind, is a limit on rollback too. The release of [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) is the first that reads a `lost` of an order for the day, and only a later release writes one. A release before [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) halts every fold of a journal that holds one, and its kill switch then cancels nothing. The entry does not say which kind of order it names. So once an account's journal holds any `lost`, no pin goes back past that release. Going forward again can halt an account too. A release before [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) can give up a closing-auction order after an entry that shows a broker's list held it, and every release from [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881) on halts on that `lost`. So after a pin back past [PR #881](https://github.com/l3a0/ithildin-runtime/pull/881), or a revert of it, the first session on a release that holds it can halt, and [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) says what a person then does. A release before [PR #893](https://github.com/l3a0/ithildin-runtime/pull/893) can give up a closing-auction order in doubt although a stored read or the broker's answer to its submit shows it, and no release halts on that `lost`. So a pin back past that merge waits while such an order is in doubt, as the same section says.

A fill in dispute, the `disputed_fill` kind, is a limit on rollback by the same rule. The release of [PR #896](https://github.com/l3a0/ithildin-runtime/pull/896) is the first that lets a `clear` end a dispute. A release before it halts on the dispute whether or not a `clear` followed, and the entry does not say whether one did. So once an account's journal holds a `disputed_fill`, no pin goes back past that release.

A strategy bundle is a limit on rollback too. The release of [PR #983](https://github.com/l3a0/ithildin-runtime/pull/983) is the first that reads the strategies' pin, `release/bundle.json`. An earlier one runs the image's strategies whatever that pin names. It also cannot read the stored plan of a session that ran a bundle, because that plan has a format of its own. So its supervisor halts as it starts after such a session ended badly with no decision journaled, its next daily report halts, and so does its check of an open sample. So once an environment's strategies' pin has named a bundle, no pin goes back past that release, even after the strategies' pin has gone back to the image. The bundle itself is no limit: `ithildin bundle set` moves an environment to another one, or to the image's strategies, under any later release that accepts it.

The journal's length is a limit on rollback too, in two ways. A release before [PR #845](https://github.com/l3a0/ithildin-runtime/pull/845) reads the journal one entry at a time, so on a long journal the host's watchdog can kill it before it has read the whole journal. A release from [PR #845](https://github.com/l3a0/ithildin-runtime/pull/845) to the one that closes [#842](https://github.com/l3a0/ithildin-runtime/issues/842) skips the journal's checkpoints, so it reads each entry from its own key, 16 at a time. By estimate the watchdog kills it after the run's stop past about 5,800 entries, and during a session past about 11,700. [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) gives each length to stop at and says what to do past it. A journal that has lost or changed an entry bars both at any length, because neither reads the checkpoint that shows the loss.

Option 2's first release is the digest built from the merge that closes [#726](https://github.com/l3a0/ithildin-runtime/issues/726), the first whose image carries a release's layer. Option 2 is in force in an environment from the VM apply that turns its switch on. Before then a pin back past that release changes no host file, because that environment's VM apply installs every one. While option 2 is in force, no pin goes back past option 2's first release, as the fourth rule of [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold) says, and the floor on a container's confinement is a limit on rollback too, once [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds it. No pin written after a confinement fix raises the floor names a digest older than it, so a release for which no other digest at or above the floor is one a rollback may write in that environment rolls back only by a revert merged to `main` or moves forward, and a release still running below the floor moves only forward, as the fifth rule of that section says.

#### What a merge that writes a new kind waits for

The pull request that reads a kind merges before the one that writes it, and the second does not wait for shadow or paper to have run a session on the first. A merge never reaches live, where the owner deploys by hand. Every release that writes the kind also reads it, so no later release halts for not knowing it. The price is that a rollback may have no release to go to. Paper takes only the digests the promotion job promotes, so it can go from a release before the reader straight to one that writes the kind. Once its journal holds such an entry, `ithildin pin set` refuses every earlier digest paper ran, as [How a pin back is checked and written](#how-a-pin-back-is-checked-and-written) says. The account then goes forward by a fix. A person keeps paper stopped with the kill switch until the fix runs, as [Bring a fix to a stopped paper account](../what-a-person-runs.md#bring-a-fix-to-a-stopped-paper-account) says. Nothing bounds the loss of a position the account still holds, and the journal loses no entry. Nothing checks a revert, so a person reads [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) before merging one.

#### How a pin back is checked and written

`ithildin pin set` holds every limit above that turns on an entry's kind, a start record's format, a journal's length or a strategy bundle, so a person lists no journal by hand before a pin. It asks one question of the digest: does the commit that built it contain the pull request that first reads each entry and start record the environment holds? An order for the closing auction in doubt, a page or a halt that says the journal lost or changed an entry, an account's caps and the restart switches sit outside that question, and [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) says which of them a person checks. `core/readers.py` answers with a row for every kind in the journal, one for each format of a supervisor's start record, one for each journal length above and one for a strategy bundle. It learns that an environment has run a bundle from the strategies' pin and from the change records under `release/changes/`, and a record it cannot read counts as one that names a bundle. A test fails when a kind has no row, so a new kind cannot ship without one. Three rules bound the check.

1. **It never goes back past option 2's first release**, [PR #737](https://github.com/l3a0/ithildin-runtime/pull/737), in any environment, whatever that environment's switch. The floor that moves with each later confinement fix is [#728](https://github.com/l3a0/ithildin-runtime/issues/728)'s, and until it is built a person checks that one by hand.
2. **It reads the journal's entries and folds none.** A rollback may be the cure for a release whose fold halts. A journal that does not read clean refuses every digest, because a lost entry could be of any kind.
3. **It covers a pin and never a revert.** A revert is a merge, which no command sees. So before one, a person reads [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past).

The figure below is a C4 dynamic diagram of the writes, and of what a crash or a failed write leaves.

```mermaid
flowchart TB
    checks["ithildin pin set checks the digest,<br/>and the person types the environment's name"] -- "a check fails" --> none["Nothing is written"]
    checks -- "every check passes" --> change["It writes the change record:<br/>who asked for the move, when and why"]
    change -- "the record is stored" --> block["It writes the block record<br/>of the digest being replaced"]
    block -- "a block stands" --> pin["It writes the pin, only where<br/>the pin is still the one it read"]
    pin -- "the write lands" --> moved["The pin names the new digest,<br/>and the next session runs it"]
    pin -- "another writer moved the pin first" --> other["It moves nothing,<br/>and the block stands"]
    block -. "it dies, or the store gives no answer" .-> stuck["The pin names a blocked digest,<br/>so the next session refuses to start and pages"]
    pin -. "it dies, or the write does not land" .-> stuck
    stuck -- "a person runs the command again" --> checks
    stuck -- "or the owner runs ithildin pin unblock" --> given["The move is given up,<br/>unless a late write still moves the pin"]
```

Three choices decide what a failure leaves.

1. **The record comes first**, as an order is journaled before it is sent. Written last, a crash after the pin would lose who moved it and why. The price is that a record can name a move that did not land. The bucket keeps each version of the pin, which shows whether it did.
2. **The block comes before the pin**, because the other order fails the wrong way. A crash after a pin written first would leave the old digest free, and a re-run of its deploy would put it back with nothing to say so. The price is that a crash between the two stops the next session, which pages, until a person runs the command again.
3. **The command never deletes a block.** Two people can answer one fault at once, and the second run rests on the block the first one wrote. A first run that lost the pin and then deleted its block would leave the bad digest free.

#### How the strategies' pin is checked and written

An environment has a second pin, `release/bundle.json`, which says whose strategies it runs. It holds `{"strategies": "image"}` or `{"strategies": "<the bundle's SHA-256>"}`, and [`ithildin bundle set`](../what-a-person-runs.md#ithildin-bundle-set---environment-e---image--bundle-sha256--folder-path---reason-why) writes it. A missing pin halts the environment, as [How the host reads the strategies' pin](#how-the-host-reads-the-strategies-pin) says.

**Why it is a key of its own.** The deploy job and paper's promotion job write `release/pin.json`. A bundle holds code that no attestation covers, so a role that could write its name could choose what runs. A key of its own lets the bucket refuse both jobs. The price is that a session's release and its strategies are two reads, which can move apart.

**Why the checkout must match the release.** The command judges a bundle with the rules in its own checkout, and works out the image's strategies from the files there. A checkout of another commit could accept what the environment's release refuses. So the command compares `core`, the journal's code, its own file, the strategies, the registrations, the reference rows and the models' and costs' code with those at the pinned release's commit. It reads them as data and runs none of that release's code. The price is that the owner sometimes checks out an older commit first, and that a corrected command waits for a release that holds it. Where paper runs a bundle, `ithildin sample open` and `ithildin sample verify` compare `core`, the registrations and `alpha/models.py`, which are all of this package's files that judging the bundle reads.

**Why paper asks what shadow ran.** A bundle can change an order as an image can, and paper's record of orders cannot be recovered. The newest session on the bundle that held a decision, among shadow's last 60, decides alone, one still running included. It finished, at least one decision of it ran with no stage halted, and its comparison with a replay matched every decision, by the same test the promotion job gives an image's comparison. So a good session never hides a newer one that differed or never finished, and a fault that a later release mended holds no bundle back. A plan of shadow's that this checkout cannot read refuses the bundle too, where it is newer than that session, because it may name the bundle. The price is that a session shadow lost costs one more on the bundle, and that paper cannot take a bundle while shadow runs it that day. The command reads shadow's bucket through a session that can only read.

A bundle asks more of shadow here than an image does. The promotion job waits for no session, and holds an image only where shadow's sessions on it show a fault, because CI has run that image. No CI runs a private bundle, so shadow's session is its first test. The price is that a corrected bundle waits for a session on shadow too.

Shadow may have run the bundle on another release than paper's pin names. The command then prints both and takes the bundle all the same, because shadow takes each release first and is often one ahead. The price is that paper can be the first to run the two together, which the comparison with a replay after its first session then judges.

**Why a change can wait for the close.** The command refuses a choice that leaves a position with nothing to close it. A decision after that check could still open one. So a change of strategy or instruments waits from 08:45 New York time until the close. So does a smaller `max_order_qty`, because one order closes a position. The day's run starts at 09:00. The command reads the hours once more just before it writes the pin, so that one write has the quarter of an hour to land in before the run reads the pin. A change of decision times waits too, because the dead-man check would then watch times the session does not keep. A corrected model for the same strategies and times passes, unless a sample is open on the old one, because a fault in the model is when a change is most urgent. So does a repair, before the day's plan is stored, of a pin whose choice nothing can read, because a run almost always halts on one. The price is that a day whose run failed for another reason cannot switch strategies before its close.

**What the command leaves to the owner.** The gate weighs every limit but `max_order_qty` at a session's own prices and times, and the journal holds neither. So a tighter limit, a larger stress record, a later decision time or another order type can make it refuse an order that closes. The command says so before the owner answers, and refuses none of them, because a strategy that always holds something could then never take one. The price is that an owner who misses it finds out from the gate's refusal, which halts the decision. The position then stays open until the owner has moved the pin again, and cleared the loss stop where that fired.

The figure below is a C4 dynamic diagram of the writes, and of what a crash or a failed write leaves.

```mermaid
flowchart TB
    checks["ithildin bundle set checks the choice,<br/>and the person types the environment's name"] -- "a check fails" --> none["Nothing is written"]
    checks -- "every check passes" --> change["It writes the change record:<br/>the old choice, the new one, who, when and why"]
    change -- "the record is stored" --> bundle["It stores the bundle,<br/>or finds the same bytes there"]
    bundle -- "the bundle is stored" --> pin["It writes the pin, only where<br/>the pin is still the one it read"]
    pin -- "the write lands" --> moved["The pin names the new choice,<br/>and the next session runs it"]
    pin -- "another writer moved the pin first" --> other["It moves nothing"]
    change -. "it dies, or the store gives no answer" .-> stuck["The pin still names the old choice,<br/>which the next session runs"]
    bundle -. "it dies, or the store gives no answer" .-> stuck
    bundle -- "the choice now has to wait for the close" --> stuck
    stuck -- "a person runs the command again" --> checks
```

The bundle comes before the pin, so the pin never names a bundle the bucket does not hold. A stopped move leaves the old choice running and stops no session, unlike a stopped move of the image's pin.

#### How the host reads the strategies' pin

A worker's role cannot read the bucket's pins, so the host reads the strategies' pin for every container, in the step that resolves the release. The step takes these actions in order.

1. **It removes the answer an earlier session left**, before anything can fail, so no process reads an old one.
2. **It resolves the release**, as [What the provisioning step writes, and in what order](#what-the-provisioning-step-writes-and-in-what-order) says.
3. **It reads whose strategies the session runs.** Where the day's plan is stored, the plan says. Otherwise the strategies' pin does. So a VM that starts mid-session runs the pair the session started with, even after either pin has moved.
4. **It fetches the bundle, where one is named.** It asks for no more than 2 MiB, the most a bundle may hold, and checks the bytes against the bundle's name, which is their SHA-256. It judges nothing else of the bundle.
5. **It writes the answer last**, in a file named `strategies` beside the pin, as `image` or the bundle's SHA-256. Its log line says which strategies those are, and whether the day's plan or the strategies' pin named them. The bundle's bytes sit in the same folder, which every container already mounts read-only.

Each process then reads the answer once as it starts and judges the bundle itself, as [Where a strategy comes from](../design.md#where-a-strategy-comes-from) says. The supervisor writes the bundle's name into the day's plan, and every other process halts where the plan names other strategies than it holds.

The figure below is a C4 dynamic diagram of a session's start on a bundle.

```mermaid
sequenceDiagram
    participant B as The environment's bucket
    participant H as The host's pin step
    participant S as The supervisor
    participant W as Each worker
    H->>B: reads the day's plan, and finds none yet
    H->>B: reads the release pin and the strategies' pin
    H->>B: fetches the bundle the strategies' pin names
    H->>H: checks the bundle's hash, then writes the answer
    S->>H: reads the answer and the bundle, and judges the bundle
    S->>B: stores the day's plan, naming the release and the bundle
    W->>H: reads the answer and the bundle, and judges the bundle
    W->>B: reads the day's plan
    W->>W: halts if the plan names other strategies than it holds
```

**Table:** What the host does where it cannot read whose strategies a session runs

| Where | What it does | Why |
| --- | --- | --- |
| A new VM, in the step that lets it enter service | It gives up the launch and pages with the step at the broker, even where the day's plan already names the strategies | The next morning would halt on the missing pin, and a rollout that fails now leaves the old VM in service, where one is up. A morning's start has none, so that day has no run until the pin reads. Where the old VM was lost instead, each new one is turned away until the pin reads, and nothing serves a cancel or the kill switch until then, which is why the page names that step |
| A VM already in service, as a session starts | It writes no answer and logs why, and every unit starts, halts and pages | The process's own page says what is wrong with the strategies and what a person does |
| Paper's overnight replay | The container starts, halts and exits, and the host pages the unit | No night reads as done where nothing says which strategies it was done for |

The price is that a release which reads the pin cannot start on an environment that has none. So each environment's pin is stored before the first such release reaches it, as [Give each environment its strategies' pin](../what-a-person-runs.md#give-each-environment-its-strategies-pin) says.

### Rule 7: systemd keeps every process running, up to a limit

**systemd keeps every process running, up to a limit.** Each unit with a start limit restarts up to it, and the host alarms when a unit reaches its limit or fails, and halts trading when a component the order path depends on reaches its restart cap across its instances. Execution's units, `ithildin-ended.service`, and capture's once this platform runs it, have no start limit.

#### Which units systemd runs

Each worker instance, two of each component per deployment on slice 1's one VM and three across the cluster, has a unit of its own, the instances of each from one template unit, all part of one `ithildin.target`. So does each supervisor instance. A deployment runs one supervisor instance until [#210](https://github.com/l3a0/ithildin-runtime/issues/210) builds the plan's lease, and as many as each component after it, as [the 2026-11-27 decisions](../design.md#2026-11-27) record. One is safe because each write it makes is create-only.

The local release file the supervisor writes holds three lines: the release, the run and the boot, as `runtime.supervisor.read_release_file` reads them. A worker's unit reads the digest on the first line as root, through the host script's `digest`, never through `EnvironmentFile=`, and a worker starts only once all three name its plan's release, its run and its boot.

**Table:** The host's units and what each runs

| Unit | What it runs |
| --- | --- |
| `ithildin.target` | Wants the supervisor, the forwarder, the watchdog and the release file's path unit. Every unit but the handler, the boot service, the start and stop timers and their services, shadow's evening timer and its service, the last send of waiting pages, and paper's overnight timer and its service is part of it, so stopping it stops them all |
| `ithildin-supervisor.service` | The supervisor's container, on the digest in the pin file |
| `ithildin-<component>@1.service` and `@2` | Each worker's two containers, on the digest the local release file's first line names |
| `ithildin-forwarder.service` | The forwarder's container, on the digest in the pin file |
| `ithildin-watchdog.service` | The host's watchdog, a process on the host rather than a container |
| `ithildin-release.path` | Starts `ithildin-workers.target`, which wants every worker instance, once the local release file exists |
| `ithildin-alarm@.service` | The `OnFailure` handler of every unit above and of `docker.service` |
| `ithildin-start.timer` | Each weekday at 09:00 New York time, `timer_calendar()`'s line, clears every unit's failures, starts `ithildin-shipper.service` where the VM has it, without waiting on it, removes the last run's release file, runs `ithildin-pin.service` to its end, and then starts `ithildin.target`. A pin step that fails pages through its own handler, and the start then starts nothing more. A pin step held back by a unit it requires that is not running pages through the pin step's handler, which names that unit, and a pin job the 17:30 stop cancelled is the stop's doing, so neither pages again. A pin step that did not pass in any other way, such as a bus `systemctl` cannot reach, fails the start, which pages. The start's limit is the sum of the limits of the settings, the firewall, a credentials run and the pin step, which it can wait on one after another, plus 120 seconds for its own calls, because Docker, which the pin step requires, carries none. It writes what the pin step waits on before it waits, so a start that runs out its limit leaves that in its journal. A target or any unit of the run already running, such as one started by hand after the last stop, fails the start, which pages, because it may run on the last run's release, and so does a list of the run's units systemd cannot give |
| `ithildin-stop.timer` | Each weekday at 17:30 New York time, `stop_calendar()`'s line, stops `ithildin.target`, waits until each of its units has stopped, for a bound past the longest unit's own stop, then removes the run's release file, and fails and pages where a unit is still running, or keeps that file and fails where systemd cannot say which units run, so no worker started by hand before the next run starts on the last run's release |
| `ithildin-boot.service` | At a boot on a weekday between those two times, starts the run as the start timer does, and at any other boot starts nothing |
| `ithildin-after-sweep.timer` and its service, on shadow alone | Every ten minutes of a weekday evening, from 18:40 to 21:40 New York time, `after_sweep_calendar()`'s lines, runs data's, execution's and the supervisor's step of the evening read in one container each, in order, as each component's own user on the digest in the pin file, which the stop leaves in place. Each try fills shadow's orders on the close once marketlake's sweep has stored the close, as [After the sweep, on shadow](06-runtime.md#after-the-sweep-on-shadow) says. Its service is not part of `ithildin.target`, takes no restart switch and no heartbeat, and pages at once through the handler above where it fails or runs past 540 seconds, once an hour while that repeats. A VM that holds no pin, as one booted after the morning's pin step, skips the try without a page |
| `ithildin-last-pages.service`, on shadow and paper | Starts once `ithildin-stop.service` has stopped the run, and after each of shadow's evening tries, and runs `ithildin-forwarder --once`, which pages the alarm lines the forwarder had not reached and ends. It starts only where the forwarder is stopped and the VM holds a pin. It takes 175 seconds at most and no heartbeat. A failure pages through the handler above, once an hour while that repeats, and systemd starts it again a minute later while the VM is up |
| `ithildin-release-replay.timer` and its service, on paper alone | Starts every 15 minutes from 18:00 to 07:00 New York time, every night of the week, by `release_replay_calendar()`'s lines, on a VM that is up. Each try reads paper's pin through the host's provisioning step, checks and pulls that release's image, and runs the overnight replay of an open sample in one container as monitoring's user, as [A new release over an open sample, on paper](06-runtime.md#a-new-release-over-an-open-sample-on-paper) says. It keeps the digest in a file of its own, so the pin file a run starts on never moves. A night whose work is done starts no container, and the host's step then ends the VM, as [How paper's VM starts and ends at night](#how-papers-vm-starts-and-ends-at-night) says. Its service is not part of `ithildin.target`, takes no restart switch and no heartbeat, and pages through the handler above where it fails or a unit it requires holds it back, once an hour while that repeats |

#### What a container's restart switch refuses

Each component has a restart switch, the String parameter `/ithildin/<environment>/restart/<component>` in Parameter Store, which the environment's bootstrap declares and writes `on`. The code never states a position, so a flip is no drift. [Automatic restarts: the switch that turns healing off](../design.md#automatic-restarts-the-switch-that-turns-healing-off) says why the switch exists. A container's unit reads its switch in four steps.

1. Each start of a container's unit runs the host script's `restart-switch`, which reads the unit's own switch under the VM's role and prints `on`, `off`, `absent` or `unread`. On a machine with no AWS, such as CI's units check, it reads the file `restart/<component>` beside the caps instead. Any other output, or none within 10 seconds, reads as `unread`.
2. A start that systemd counts as a restart, and whose switch does not read `on`, ends with 8 before the container starts. Every unit but execution's lists 8 in `RestartPreventExitStatus`, so systemd restarts it no further. The caps file leaves 8 out of each unit's `keeps`, so the failure handler reads the unit as down rather than as ended on purpose. For a component the order path depends on, no instance running counts as its restart cap reached, so the run halts.
3. Execution's unit restarts on any exit, so it hands the position to the container as `ITHILDIN_RESTART_SWITCH`, and `runtime/restarts.py` decides the start from it. Execution starts halted where its switch is absent or unread at any start, or off at a restart. A unit written before the switch hands no variable, and the start then reads no switch. That covers a VM whose apply has not yet installed these units, and a rollback of the units, and it ends once every environment's VM runs units that hand the variable in.
4. The supervisor reads every switch at most once a minute, in one call or from the folder. It writes the positions into each heartbeat and pages on a switch found off at its first read and on each flip, each flip under a cause of its own. From Parameter Store a read makes at most two tries, so one dropped connection pages nobody, and a denied read is not tried again. A read that still fails pages once as the fault begins, and a read that keeps failing pages no more. Each beat after a failed read carries no positions, never the last ones read.

A boot inside the session's window starts every unit afresh, with systemd's count of its restarts at 0, so every container runs whatever its switch reads. The switch refuses restarts, and a boot is a start.

The release's own units, which an environment takes from the image only where [its `layered` switch](#which-environments-take-the-releases-layer-from-the-image) is on, today `ci` and paper, call the VM's host script for the switch, since the import rule keeps the release script from loading the host's code. A VM whose host script predates `restart-switch` reads every switch as `unread` for such a release, which refuses each restart and starts execution halted, so a layered environment's VM apply goes first. The price is that the switch has two readers on a host, the host script at each start and the supervisor each minute, and the two can disagree for up to a minute after a flip. The start's read decides the restart, and the supervisor's page reports it. A second price falls on the forwarder, which no other unit stands in for. A restart whose read of its switch fails is refused, so one failed read turns the forwarder's next crash into an outage, and the host's journal stops reaching its log group until a person starts it.

#### Where the VM's image comes from

A VM that installs its packages when it boots depends, at every launch, on the services it installs from. On 2026-12-03 Ubuntu's snapshot archive answered 503, Docker could not install, and a new VM sat until its launch hook's hour ran out. So each environment's VM boots from an image of its own that already holds Docker and `gh`, and a launch reaches neither Ubuntu's archive nor GitHub's releases.

EC2 Image Builder, AWS's managed service for building machine images, bakes the image, and `infra/modules/vm/vm_image.tf` describes the build. It builds in five steps.

1. The image's inputs are Canonical's Ubuntu image of the release `.ubuntu-version` names, the snapshot of Ubuntu's archive, `gh`'s release and its SHA-256, the two scripts that build and check the image, and the template of the document that runs them. The first 16 hexadecimal characters of their SHA-256 are the image's key. The template is hashed before its environment's name is filled in, so shadow's and paper's keys match for the same inputs.
2. Each plan looks for an available image this account owns that carries the key and its own environment as tags. Where one exists, the launch template names it, and nothing is built.
3. Where none exists, the apply builds one. Image Builder launches Canonical's image on the VM's machine type, in the VM's subnet and behind its security group, under a role that reads the build's component, writes its log and takes Image Builder's steps, and reaches nothing of the environment's. On it, `vm_image.sh.tftpl` turns off automatic upgrades, installs Docker from the archive's snapshot over HTTPS, and installs `gh` from its release once its SHA-256 matches. Then `vm_image_check.sh.tftpl` refuses an image whose `gh`, apt sources or upgrade timers differ from what the build pins.
4. Image Builder makes the image, tags it with the key, its parent, its two pins and its environment, and terminates the build's instance. A failure in either script makes no image and fails the apply.
5. The launch template names the new image, so the apply makes a new template version and the rollout refreshes the VM. The next plan finds the image by its key, so Image Builder's records of that build leave the state without being deleted.

The figure below is a C4 dynamic diagram of an apply that finds no image of its key.

```mermaid
sequenceDiagram
    participant Apply as Shadow's apply
    participant EC2
    participant IB as EC2 Image Builder
    participant Build as Build instance
    Apply->>EC2: looks for an image tagged with the key
    EC2-->>Apply: finds none
    Apply->>IB: makes the build settings, component, recipe and distribution, and starts the build
    IB->>Build: launches Canonical's image in the VM's subnet
    Build->>Build: installs Docker from the snapshot and gh by its SHA-256
    Build->>Build: checks gh, the apt sources and the upgrade timers
    IB->>EC2: makes the image, tagged with the key
    IB->>Build: terminates it
    IB-->>Apply: names the image
    Apply->>EC2: makes a launch template version that names the image
```

So an image is built only when Canonical's image, the snapshot, `gh` or a script moves. A change to `host/` alone builds nothing, because the host's files still come from GitHub at the VM's first boot, as [Where the host's files come from](#where-the-hosts-files-come-from) says. The apply role deletes no image, so every earlier image stays until the owner deregisters it. A revert of a pin's move finds the earlier image by its key while that image is still registered, so a rollback by revert commit, as [What rolls back a VM image that fails after its refresh](#what-rolls-back-a-vm-image-that-fails-after-its-refresh) describes, builds nothing either. A revert of a move whose build failed finds the earlier image by its key the same way and builds nothing, and the records that failed build left keep the same inputs from merging again until the owner deletes them. Image Builder's recipe refuses a parent that is not Canonical's arm64 image of the release `.ubuntu-version` names. The launch template refuses an image that this account did not bake for shadow from that parent, or that is not for arm64.

The apply waits up to 45 minutes for a build, inside the hour its credentials last. A build that runs longer goes on in Image Builder, the apply fails, and the next apply finds the image by its key. Image Builder's own test phase is off, because the refresh tests the image on the VM itself, whose launch hook completes only once the host's checks pass.

Five other routes were turned down.

1. Shadow's bucket could hold the pinned packages, and a VM would install them from it at boot. The apply role would need a writer on the bucket, and every launch would still install at boot.
2. A fallback to Ubuntu's current archive serves versions no test has run.
3. A workflow of this repository's own could launch Canonical's image, run the script and call EC2's CreateImage. It would be a build pipeline this repository writes and keeps, and the apply role would need to terminate instances and deregister images.
4. Packer, HashiCorp's image builder, adds a tool to CI and needs the same grants.
5. OpenTofu's `aws_ami_from_instance` images an instance without waiting for its start-up to finish.

Image Builder passes the design's rules where these do not. It is a managed service, with no charge beyond the instance it builds on and the image it keeps. The build's instance holds a role of its own that reaches nothing of the environment's, and the credential that changes the VM, which is shadow's apply role and paper's VM change role, gains Image Builder's create, change and read calls under the VM's name and no delete. The build's instance is terminated after each build, so no machine holds the image's state, and the key on each image is what says which inputs made it.

Paper's account bakes its own image from the same inputs as shadow's, and owns the image it launches. The key on each image names no environment, so paper's image carries the key of the inputs shadow tested, and the two keys match. Paper's launch grant keeps paper's own `ec2:Owner`. Its bootstrap makes an image build role and an Image Builder service-linked role of paper's own, and its VM change role builds the image, as [Which credentials each runtime account holds](#which-credentials-each-runtime-account-holds) says. No principal of shadow's account can change what paper's VM boots. Image Builder's distribution could instead copy shadow's image into paper's account, where the copy would be owned by paper. That is turned down, because it needs a role in paper's account that trusts shadow's account to make images there, and paper's VM can reach paper's broker key. Paper bakes only in a run of `tofu apply (paper VM)` in `paper-vm`, which admits only `main`, and its first bake runs in the run of the merge that adds that job. A test of `infra/modules/vm`, the module both shadow's VM and paper's VM call, refuses a distribution that shares, copies or exports the image, writes anything beyond it or names an encryption key, with shadow's inputs and with paper's. Each account's block on public sharing of images also stops a public share, and paper's must hold before its first bake. The block is the owner's step at the apply that makes paper's VM change role.

At ten times the load, this doc proposes that live does the same, so every environment runs an image built from the same inputs, and the inputs shadow tested are the inputs live runs.

The price has five parts.

1. The apply that moves a pin waits 20 to 40 minutes for the build, an estimate that the first build on shadow will measure.
2. Each image keeps a snapshot of the blocks it uses, a few GB, at EBS's list price of 0.05 US dollars per GB a month in us-east-1. An image is never deleted by the apply, so removing an old one is the owner's, by hand, and deregistering it ends the rollback to it, because a revert to its inputs then fails with Image Builder's "already exists" until the owner deletes that image's records.
3. Until a VM has run on the baked image, the apply role keeps its grant to launch Canonical's images, so a rollback to a launch template version from before the bake still launches. [#457](https://github.com/l3a0/ithildin-runtime/issues/457) removes that grant afterwards.
4. Image Builder's service-linked role must exist in each account that bakes before its first build, and each bootstrap makes it, as [Set up the shadow environment](../what-a-person-runs.md#set-up-the-shadow-environment) and [Add paper's VM change role and the `paper-vm` environment](../what-a-person-runs.md#add-papers-vm-change-role-and-the-paper-vm-environment) say.
5. Paper pays its own bake and its own snapshots, in the same amounts as shadow, rather than share shadow's image.

#### Where the host's files come from

`runtime/units.py` writes every unit, the users and the directories from the release's table in `runtime/deployment.py`, one set per environment. `scripts/write_host_units.py` commits each set under `host/<environment>/`, with its units in `systemd/`, except each container's where [the image carries it](#which-environments-take-the-releases-layer-from-the-image), its users in `sysusers.d/`, its directories in `tmpfiles.d/` and, on AWS, the environment's values the provisioning step reads in `machine.toml`. The host's own commands, which the handlers, the watchdog, the boot and the start timer run, are `host/ithildin_host.py`, which uses the system's Python and its standard library alone, because the VM holds no copy of the runtime's package. The handler reads the environment's name and the path of the push topic's address file from `/run/ithildin/host/settings.toml`, as `host_settings` in `host/ithildin_host.py` says. Each container reads its settings file at the paths `CONTAINER_PATHS` in `runtime/units.py` names, and each unit reads the pin. `tests/test_host_units.py` fails when a committed file differs from what the table writes.

On shadow the files reach the VM through its start-up data, which `infra/modules/vm/vm.tf` writes from `infra/modules/vm/vm_start.sh.tftpl` when `infra/shadow/vm.tf` calls it with shadow's host files. The scripts and `host/shadow/` together run past AWS's 16 KB limit on start-up data, so the start-up data carries the commit that last changed a file shadow's VM fetches, `host/ithildin_host.py`, `host/ithildin_provision.py` or a file under `host/shadow/`, and the SHA-256 of each file, which the apply reads from its checkout of `main`. Docker and `gh` are already on the VM's image, as [Where the VM's image comes from](#where-the-vms-image-comes-from) says. At the VM's first boot the start-up data does five things, inside a limit of 900 seconds.

1. It turns off apt's unattended upgrades and their daily timers, and holds every snap, so nothing on the VM changes in place.
2. It stops when the image lacks Docker or `gh`, before step 3 fetches the host's files, and abandons the launch hook, and otherwise writes the versions the image holds to the start-up log.
3. It fetches each host file from GitHub at that commit, refuses any whose SHA-256 differs, and installs the scripts and `machine.toml` under `/usr/lib/ithildin/` and the units, users and directories where systemd reads them, through `install` in `host/ithildin_provision.py`, which CI's units check runs on `host/ci/` too. It writes `/etc/ithildin/provision.toml`.
4. It writes `/usr/lib/ithildin/trusted_root.jsonl` with `gh attestation trusted-root`.
5. It starts the units a boot starts.

Before step 1 it fetches `host/ithildin_provision.py` from GitHub at that commit and checks it against its SHA-256. A failure at any later step, or a run past the limit, then calls that script's `abandon`, which completes the launch hook with `ABANDON`, so the group ends that VM within minutes rather than at the hook's heartbeat, an hour later. What the group does next is in [What happens when a new VM's checks fail](#what-happens-when-a-new-vms-checks-fail). Two cases still leave the VM to the heartbeat: a failure before that script is in place, such as GitHub not answering, and an abandon Auto Scaling refuses or never answers, which only the VM's own output records. Once step 5 has started the units, the start-up data abandons nothing, because the hook's unit then holds the hook. Moving any host file changes the start-up data, and moving the snapshot, `gh` or Canonical's image changes the VM's image. Either makes a new template version, so it rolls out by refresh. `.github/workflows/infra.yml` applies on a merge that changes `host/` or `.ubuntu-version` for that reason. Three other routes were turned down.

1. Shadow's bucket would need a writer the apply role does not have.
2. Baking the host's files into the VM's image would build an image on every change to `host/`, which moves far more often than Docker or `gh`, and each build adds 20 to 40 minutes to the apply.
3. The start-up data alone is too small.

The price is that a first boot needs two outside services: GitHub's file server, and the trust roots `gh attestation trusted-root` reads. Pulling the runtime's container image needs GitHub too. The trusted root is written once, at first boot, so a VM keeps it until the next refresh, and a root that changes before then makes every pin check refuse, which pages.

##### Which environments take the release's layer from the image

Each row of the release's table carries a switch, `layered` in `runtime/deployment.py`, which says whether that environment takes the release's layer from the image. It is on for `ci` and paper. Shadow keeps every host file from the VM apply, as above, until [#727](https://github.com/l3a0/ithildin-runtime/issues/727) turns its switch on.

1. **With the switch off**, `host/<environment>/` holds every file, each container's unit included, and the pin step installs nothing from the image. Its caps file is one table, and no settings file names `layer` or `executions`, so a pin back to a release from before [#726](https://github.com/l3a0/ithildin-runtime/issues/726) reads every file it is given.
2. **With the switch on**, `host/<environment>/` holds the VM's layer alone. Its caps file names how many of each container run in a `[counts]` table, and `units.env` names the registry each release unit pulls from and the folders only that environment mounts. The pin step copies the release's layer out of the verified image, reads it as [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold) says, and installs it.

The release's layer is the same for every environment. The image holds it at `/usr/lib/ithildin-release`, written at build time by the image's own `runtime/units.py`. Its version 1 holds these thirteen files.

1. `layer.toml`, which names the version.
2. `caps.toml`, the release's part of the failure handler's table: each capped container's cap, whether it is on the order path, the exit codes after which it does not restart other than 8, its unit's name with no instance number, `execution_halted_past`, and `[most]`, the most of each container the release's code allows.
3. `ithildin_release.py`, the code root runs for a container's unit: `digest`, which reads the pin or the release file, and `stopped`, the stop handler. It is `host/ithildin_host.py`'s own code for both, and `tests/test_release_layer.py` fails when the two differ.
4. The unit of each of the nine containers, the supervisor, the seven workers and the forwarder, with no instance number on a worker's.
5. `ithildin-release.path`, which starts the workers once the supervisor writes the release file.

The pin step installs the units in `/usr/local/lib/systemd/system` and the rest in `/usr/local/lib/ithildin`, where no Ubuntu package installs a file. It owns both folders whole: it removes a file the new layer does not list, and it refuses, removing nothing, anything in them that is not a regular file. The VM layer's install checks that both are empty before it installs anything. The watchdog's unit, `ithildin.target`, `ithildin-workers.target`, the failure handler and its unit, and every provisioning unit stay in the VM's layer. The watchdog stays there because it is no container's unit, it reads the heartbeat folder with no count, and it watches the release's containers. The workers' target stays because its `Wants=` names each instance, so it carries the counts.

Each container reads the execution count from its own settings file, which the VM's settings step writes from the VM's counts beside `layer = "release"`, so execution divides the broker's rate limit by the deployment's count rather than its release's. A file that names one of the two keys without the other is refused, so a missing count never reads as one. A deployment runs on one VM in slice 1, so `vms = 1` in the VM's counts, and the VM's count is the deployment's. No read across a deployment's VMs is built, so a VM layer naming more than one VM refuses every release's layer, and growing an environment to a cluster under [Rule 11](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) builds that read first.

CI's `ci` row names a folder, named pipes and a lake folder in place of AWS. So `host/ci/` differs from shadow's VM layer in four things alone, and `tests/test_host_units.py` fails when it differs in anything else.

1. Its `units.env` names those folders and the check's own registry.
2. Its caps file names a folder where shadow's names a bucket, and holds no account.
3. It has none of the provisioning step's units or its `machine.toml`. In their place, its `ithildin-pin.service` stands in for the pin step, and installs the release's layer from the pin `scripts/units_check.py` wrote, through the pin step's own reader and install.
4. It has no evening step after marketlake's sweep, because CI's one machine has no lake or session to run it on.

So CI's units check runs the same container units paper runs and shadow will run, and `tests/test_host_units.py` holds each of them equal to shadow's own unit once the VM layer's values are read in.

#### Whether the host's files should follow the pin

Each release's container image carries the host files that change with it, each container's unit and the code that root runs for it included, and the pin step installs them from the verified image at each session's start, under the five rules of [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold). Each environment has a switch, which is on for CI and paper. Until [#727](https://github.com/l3a0/ithildin-runtime/issues/727) turns shadow's on, the host's files reach shadow's VM only through the VM apply, as [Which environments take the release's layer from the image](#which-environments-take-the-releases-layer-from-the-image) says. [Why option 2, with the units and code in the image](#why-option-2-with-the-units-and-code-in-the-image) gives the metrics and the price.

##### Why the question comes up

A release reaches a VM through the pin, at a session's start. The host's files, other than those the image carries where the switch is on, reach it only through a `tofu apply` of the VM and an instance refresh, as [Where the host's files come from](#where-the-hosts-files-come-from) says. The two move at different times. So the promotion checks that paper's VM runs the host files of the digest's commit, and holds the digest back where they differ, as [The rules that keep the environments apart](#the-rules-that-keep-the-environments-apart) says. From 2026-12-11 that check held back paper's first promotion every night, because paper's VM apply waited for the owner, until paper took its first pin on 2026-12-14.

Two changes remove the wait for a person.

1. A change to paper's VM applies as soon as the owner merges it, whatever the time, as [When a refresh may run](#when-a-refresh-may-run) says.
2. The `paper-vm` environment names no required reviewer, so a change to paper's VM waits for no approval once the owner merges it. A reviewer would not stop an agent, because agent sessions use the owner's GitHub login, and a merged change to paper's VM stays one of the routes to paper's broker key under [What guards the key inside each environment's account](#what-guards-the-key-inside-each-environments-account).

What they leave is measured below.

##### What the host's files changed in 30 days

In the 30 days to 2026-12-13, counted at `f9cea86f`, 15 of the 230 merges to `main` changed a host file: `host/ithildin_host.py`, `host/ithildin_provision.py`, a file under `host/paper/` or `host/shadow/`, or `.ubuntu-version`. The full list and each merge's diff sit in [#691's measurement](https://github.com/l3a0/ithildin-runtime/issues/691).

**Table:** The 15 host-file merges from 2026-11-13 to 2026-12-13, by what each changes on the VM

| What it changes | Merges | What they changed |
| --- | --- | --- |
| No behaviour, though the VM still refreshes and the promotion still waits for it | `f9cea86f`, `8a7f3b70`, `6059fc44`, `9a360857` | Comments, and a clock passed in for tests |
| What a session runs | `81b24de5`, `b486f896`, `9dc61a1f`, `1e7e4cf3` | Execution's unit, the restart caps and the handler that enforces them, and the instance id the settings step writes |
| What a VM does at boot or launch | `b13cba5e`, `fd707b90`, `2800f628`, `389c2958`, `7aeedb85`, `1d552736`, `f01bee48` | `.ubuntu-version`, the first units, the provisioning step, the clock step, the start-up abandon and paper's first host files |

Every merge in the last row landed from 2026-12-01 to 2026-12-04, while the host was first built. Every host-file merge since then changes only what a session runs, or a comment.

##### What can still cost a night's promotion

A night's promotion is lost when paper's VM holds a host-file change that the digest shadow's pin names lacks. Then the promotion finds paper's VM ahead and waits for shadow's next digest. While paper's switch is on, only a change to `.ubuntu-version` or to a file that stays on the VM counts, because `host/paper/` holds no file the image carries. A change to the stop handler or the digest read still counts, because `host/ithildin_host.py` stays on the VM and holds the same code. That happens when a host-file merge's own publish run fails, so shadow keeps running an earlier digest while paper's VM moves past it.

The promotion has a slot every 15 minutes from 23:00 UTC, as [The rules that keep the environments apart](#the-rules-that-keep-the-environments-apart) says. GitHub created runs for few of those slots. From the night of 2026-12-04 to that of 2026-12-12 it created 16 inside the nights' windows, out of 504 slots at 56 a night to 12:45 UTC, as [#691's count](https://github.com/l3a0/ithildin-runtime/issues/691#issuecomment-7677792345) shows, and the first run of each window came 2 to 13 hours after 23:00, always after the apply.

The replay on GitHub's schedule as it fired loses 2 of the 5 weekday nights from 2026-12-07 to 2026-12-11 under leaving things as they are and under option 2 alike, both to `81b24de5`'s failed publish, as [#691](https://github.com/l3a0/ithildin-runtime/issues/691) works out.

The promotion once waited for shadow to be healthy on a digest, which took a shadow session. A second way cost nights then: a host file merged and its digest reached shadow's pin after shadow's session had started at 09:00 New York time, while paper's VM applied `main`'s head at once. The rest of this section's counts, and the table of the options below, replay the 15 merges under that wait, against when each digest reached shadow's pin, the end of its publish run. They are the counts the choice between the options was made on.

1. Of the 6 weekday nights from 2026-12-04, when paper's first host files merged in `f01bee48`, to 2026-12-11, 3 lost for certain and 1 possibly. Counted from 2026-11-13, the replay finds 3 more on 2026-12-01 to 2026-12-03, before paper had host files of its own, so those assume a paper VM that did not yet exist.
2. Of the 5 weekday nights from 2026-12-07 to 2026-12-11, 3 lost for certain.

The possible loss is `6059fc44`, merged in the evening, which costs 2026-12-04 only where the promotion ran after its apply. The three since 2026-12-07 cost three nights between them.

1. `9dc61a1f` merged at 08:51 New York time and reached shadow's pin at 09:08, which costs 2026-12-09.
2. `8a7f3b70` merged at 10:08 New York time, which costs 2026-12-10.
3. `81b24de5`'s publish run failed, which costs 2026-12-11, and 2026-12-10 as well, which `8a7f3b70` already costs. Shadow ran `7aa3482d`'s digest that day while paper's VM would have held `81b24de5`'s files.

The replay refreshes shadow's VM as soon as its change merges, during a session too, because no apply on shadow waits for the time of day.

The same nights leave a second fault. After such a night paper's VM runs newer host files than paper's pin, and paper's next session runs the old release on them, a pair shadow never ran. Such a pair halts a session or words a page wrongly. With paper's switch off, the failure handler could judge execution's restarts against a cap the older release does not enforce. With it on, that cap comes from the image with the release, so only the files that stay on the VM can differ. Any order it sends still passes the risk gate, whatever the host's files say.

A rollback makes the same pair today, on shadow for every host file and on paper for the files that stay on its VM. A rollback pin names only a digest, so a pin back past a host-file change runs the earlier release on the newer files.

Nothing counts either fault today. A wait at the host-file check prints a line, pages nothing, and sends only the promotion's `Ran` metric, so no metric tells a wait from a pass, and no run record names the host files' commit beside the digest. [#505](https://github.com/l3a0/ithildin-runtime/issues/505) would add that commit to a drill record only. Paper's first pin was written on 2026-12-14 by promotion [run 49208810929](https://github.com/l3a0/ithildin-runtime/actions/runs/49208810929), before paper's VM had run any session, as [#574](https://github.com/l3a0/ithildin-runtime/issues/574) says, so on paper neither fault had happened by then.

##### Four options

The options keep the numbers [#691](https://github.com/l3a0/ithildin-runtime/issues/691) gives them.

1. **Fetch the host's files at the pinned commit when a session starts.** The VM reads the digest's commit from its deploy or promotion record, and fetches each file from GitHub at that commit.
2. **Ship the host's files in the release's container image.** The image carries the files that change with the release, and the pin step installs them from the verified image at each session's start. This differs from baking them into the VM's machine image, which [Where the host's files come from](#where-the-hosts-files-come-from) turns down, because the container image is built on every merge already.
3. **Apply each VM at the digest its pin runs next.** Paper's VM job applies the host files of the digest the promotion takes next, or of a rollback written to paper's pin, and shadow's applies those of the digest its pin names, never `main`'s head, so the promotion finds the two equal.
4. **Leave things as they are.** The host's files keep following the VM apply at `main`'s head, and the two changes above keep that apply from waiting on a person.

##### What shipping the host's files in the image must hold

Option 2 makes the files the image carries part of the release, so every environment runs them with the release shadow ran them with, a rollback included. The figure's floor is the merge commit of the latest confinement fix, and a digest is older than the floor when its commit does not contain that merge, as the fifth rule below says. The release's layer is the host files the image carries. The VM's layer is what the second rule below keeps on the VM, which still follows the VM apply.

The figure below is a C4 dynamic diagram of a session's start on paper under option 2. Paper's pin step takes every step the figure gives it but step 4, the floor's check, which [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds with the page of the fourth case below.

```mermaid
sequenceDiagram
    autonumber
    participant sign as sign.yml on main
    participant promote as The promotion
    participant pin as Paper's pin step
    participant systemd as systemd on paper's VM
    sign->>sign: builds the image with each container's unit and the code that root runs for it, and attests it
    promote->>pin: writes paper's pin to a digest shadow ran
    pin->>pin: checks the attestation, the promotion record and that no block names the digest
    pin->>pin: refuses a pin written since the floor rose that names a digest older than it
    pin->>pin: reads the release's layer from the verified image without running it
    pin->>pin: refuses the whole layer if it cannot install it, as the third rule lists
    pin->>systemd: installs the layer and reloads
    systemd->>systemd: starts each container under the unit its own release carried
    Note over pin,systemd: A refused attestation, record or block check starts no container and pages with its reason. A refused layer or floor check also names a release to pin or a VM apply
```

The figure leaves out four cases. The first three take the same steps, and the fourth adds a page.

1. A day whose run already has a plan, where the pin step takes the plan's release rather than the pin.
2. A rollback pin, which names an earlier digest.
3. A replacement VM mid-session, which installs the day's plan's release.
4. A pin written before the floor rose that names a digest older than it, which runs, and the session pages, as the fifth rule says.

Five rules hold for the build.

1. **The image carries each container's unit and the code that root runs for it, and a compromised build step reaches root.** That code is the part of `host/ithildin_host.py` that each container's unit runs, such as its stop handler. Each container unit's `docker run` line sets its user, drops every capability, makes its root read-only and mounts only its own credentials. Once an environment's switch is on, as paper's is, the pin step installs those lines and that code from the image, so a compromised build step reaches root on that environment's VM, the VM's role and every worker's credential. Where the switch is off, as on shadow, it reaches what its own containers' roles reach. Even with its switch off, paper's key would be within that reach, because execution's container runs code from the image and reads the key. Root can also rewrite the VM's layer, the pin step and its check of the attestation among them, so a pin back to a clean digest does not remove a compromised release. Recovering from one replaces every VM and renews every credential the VM's role reaches, paper's broker key included. [Recover from a compromised build](../what-a-person-runs.md#recover-from-a-compromised-build) holds those steps, and [#741](https://github.com/l3a0/ithildin-runtime/issues/741), part of [#691](https://github.com/l3a0/ithildin-runtime/issues/691), drills them.
2. **What the VM needs before a session, and what checks the release's layer, stays on the VM.** The build lists each file on [#691](https://github.com/l3a0/ithildin-runtime/issues/691), and the list holds at least these.
   - The settings step, which the pin step, the credential writer and the firewall require.
   - The pin step and its install, the credential writer, which reads the users file between sessions, the firewall, the clock step and the launch hook, each with its unit.
   - The failure handler and its unit, which read the host's settings before they can page.
   - `ithildin.target`, and the reader of the release's format, which knows each version's list of files.
3. **The VM's layer reads the release's layer through one format with a version, and refuses a release it cannot install.** [#691](https://github.com/l3a0/ithildin-runtime/issues/691) says how the install is built.
   - **What the release carries.** Each version lists the release's files, and no version's list names a file the second rule keeps. The install puts exactly the listed files where no file of the VM's layer lives. The list holds each container unit and each file that describes one, such as its restart cap and the exit codes after which it does not restart. The supervisor and forwarder units among them wait for the VM's pin step. The failure handler reads those files from the release's files.
   - **What stays in the VM's layer.** Whatever names the environment or the VM stays there: its deployment, its accounts, the bucket a halt is stored in, the registry a unit pulls from, the folders only one environment mounts, and how many of each container run on each VM and across its deployment. CI's VM layer supplies a stand-in for the pin step. So the release carries one set of container units for every environment, the test environment included, and growing an environment to a cluster changes no release. CI installs the release's layer through the VM layer's own reader and install.
   - **What the counts must hold.** Three outcomes hold for each container the release names, and [#691](https://github.com/l3a0/ithildin-runtime/issues/691) says how each is built.
     1. Every instance on every VM of a deployment reads the same deployment count for its container, and the counts each VM's layer sets for that VM add up to that deployment count, so execution's shares of the broker's rate limit, with the contract-suite run's share and every bucket's tokens, stay within 75% of the limit, as [How the broker's rate limit is shared](05-building-blocks.md#how-the-brokers-rate-limit-is-shared) says.
     2. No deployment's count for a container is above what the release's code allows, such as one supervisor until [#210](https://github.com/l3a0/ithildin-runtime/issues/210) builds the plan's lease, and at most three execution instances, past which the request budget's shares pass 75% of the limit, and none is zero for a container that serves cancels and the kill switch.
     3. A count that is missing, a deployment count that differs between its VMs, counts for each VM that do not add up to the deployment count, or a count that breaks either bound refuses the release's layer whole, with the same result as any other refused layer, and never reads as zero.
   - **How the format changes.** The VM's layer reads every version from option 2's first release on, so a change to the list, such as adding or retiring a container, is a new version that a VM apply brings before any release uses it.
   - **The switch.** Each environment's row in the release's table turns option 2 on or off for that environment. With it off, the VM apply installs every host file and the pin step installs nothing from the image, which is also how option 2 is undone, with the release's files at their content on `main`. With it on, the VM apply installs the VM's layer and the pin step installs the release's layer. [Which environments take the release's layer from the image](#which-environments-take-the-releases-layer-from-the-image) lists the files of each layer and where they go.
   - **What a refused layer does.** A layer is refused whole when it is missing, when its version is one the VM's layer does not read, or when it does not match its version's list: a file off the list, a listed file absent, a drop-in folder, a link or a path that leaves the layer. It is refused whole, too, when a count breaks an outcome above. No container starts, no release's files stay installed, and the page names the reason, a release to pin instead where one would install, and the VM apply that would fix the VM's layer where that is the cause. The page also names the broker's console, where a person cancels resting orders until a release installs, because no container runs to act on a cancel or a pull of the kill switch. On shadow, whose simulated broker has no console, it says no step waits at a broker. These refusals check the release layer's shape and the VM layer's counts, which stops a faulty build from mixing files. They do not check each unit's user or mounts, which `tests/test_host_units.py` holds in CI before a release is built, and they cannot stop a compromised build, whose code already runs as root, as the first rule says.
4. **Both host scripts, `host/ithildin_host.py` and `host/ithildin_provision.py`, split, one file per layer. While option 2 is in force, no pin goes back past option 2's first release. Undoing option 2 moves the release's files, at their content on `main`, back into the VM's layer.** An image from before option 2's first release carries no release's layer, so the install refuses it, as the third rule says. When an environment moves onto option 2, and when it moves off it, the pin and the VM apply move in a fixed order, so no session meets a layer its install refuses. Going forward, an environment's VM apply takes the split only after one of that environment's own sessions has run under option 2's first release or later, on the host files from before the split. Going back, the VM apply installs the undo before the pin takes a release from before option 2's first release. While paper has a registered sample open, each refusal the third rule names, and the undo, are drilled on shadow before paper's switch turns on. While none is open, no drill gates paper's switch, and the drills are still built and run on shadow. [#691](https://github.com/l3a0/ithildin-runtime/issues/691) says how each environment keeps that order, a mid-session refresh and a failed publish run included, and how paper stays out of the drill.
5. **Whoever writes a pin also chooses each container's confinement and the code that root runs for it.** On paper that is the owner, the promotion or an operator session, and on shadow the deploy or a person's rollback. While option 2 is in force, the choice is among attested digests on `main` whose image carries a release's layer of a version the VM's layer reads, that the environment holds a deploy or promotion record for and no block names. Option 2 also bounds that choice with a floor, the merge commit of the latest confinement fix. A digest is older than the floor when its commit does not contain that merge. [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds the floor. Until it does, no pin step and no promotion checks a digest against the floor, and the check by hand in [What no rollback may go past](../what-a-person-runs.md#what-no-rollback-may-go-past) is the only guard against a pin that undoes a confinement fix. A digest that a refused layer's page names to pin needs that check and every other check in that section, because the page makes none of them.

   - **What raises the floor.** While option 2 is in force, each fix to a container's confinement raises it, and no pin written after it rises names a digest older than it, so a pin back never undoes a confinement fix.
   - **Who moves it.** Only a merge to `main`, which is the owner's, and the floor rises when a fix merges, whether or not its publish succeeds. Each pin step reads the floor, and when its pin was written, from places no pin write can change and the pinned image does not supply. A floor or a pin's write time that cannot be read never reads as no floor or as a pin written before it rose, and refuses the release's layer whole.
   - **Which pins it binds.** A pin already written when the floor rises keeps running, so a raise never stops a session that serves cancels and the kill switch. Each session that starts on a digest older than the floor pages, naming the floor, a release at or above it and how a person stops a bad release meanwhile, until a later pin passes it. A pin write after the floor rose that names a digest older than it is refused and leaves the old pin in place, and a pin step that finds such a pin refuses the release's layer whole, as the third rule says a refused layer does. That holds for a forward promotion too, such as of shadow's digest from before a fix merged, which costs paper every promotion that would move paper's pin after a fix merges and before the digest it would take is at or above the floor. That lasts until such a digest reaches shadow's pin, which a failed publish or deploy can stretch to days. A promotion the floor would refuse ends before it writes its promotion record, so it writes neither a promotion record nor paper's pin, and still reports to the promotion check and prints the step that refused it. It pages only once the refusal has lasted past a written bound since the floor rose, under a reason of its own, because a refusal that clears itself when shadow catches up needs no person. The rule refuses a forward promotion because telling a pin back from a forward one would need a record of the pin replaced that no pin writer can change.
   - **The way back.** A release has no way back by pin where no other digest at or above the floor is one a rollback may write in that environment, meaning an earlier digest the environment has run that this rule's opening admits and that the limits on rollback in [Rule 6](#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) and the paragraphs after it allow, which is always true of the first digest at or above the floor the environment has run. Such a release rolls back only by a revert merged to `main`, which publishes, deploys to shadow and promotes like any release, or moves forward to a later release at or above the floor. A release below the floor moves only forward the same way. Until one of those runs, a pin rollback there is refused and leaves the pin unchanged, while any kill switch pull the rollback took first stays set until a person clears it. The refused pin write's page, and the page of a session started below the floor, name how a person stops a bad release meanwhile with the switches and the broker's console, needing no pin back, that on shadow no step waits at a broker, and how paper still moves forward once a release at or above the floor is ready. Those steps are how-to, so [#691](https://github.com/l3a0/ithildin-runtime/issues/691)'s build writes them on [What a person runs](../what-a-person-runs.md) beside the rollback steps.

     A bad release that no pin back can replace is kept from promotion to an environment that does not run it by a block in that environment's bucket. A block never names the digest that environment's own pin still runs, because it would refuse that environment's next session, which serves cancels and the kill switch.
   - **What the build says.** [#691](https://github.com/l3a0/ithildin-runtime/issues/691)'s build says where the floor is kept, what a refused pin write pages, and how each refusal, the page of a session started below the floor, the promotion refusal's page and the revert are drilled, the promotion's refusal on paper's own promotion job and the rest on shadow. While paper has a registered sample open, they are drilled before paper takes its first confinement fix. While none is open, no drill gates it.

Of the 15 merges, 3 would have shipped in the image.

1. `9dc61a1f`, which changes execution's unit and the restart caps.
2. `f9cea86f`, which changes only comments, in `host/ithildin_host.py` and the restart caps files.
3. `8a7f3b70`, which changes only comments in `host/ithildin_host.py`.

`81b24de5` changed the failure handler, `1e7e4cf3` the settings step, and `b486f896` the failure handler's unit and the start-up install, which the second rule keeps on the VM. `6059fc44`, `9a360857` and every merge in the boot row changed the provisioning step or the boot files, which stay on the VM too.

With each container's confinement kept on the VM, the release's layer could carry only data the VM's layer reads and checks, such as the restart caps and the settings keys. None of the 15 merges changed only such data, so none would have shipped in the image.

##### What each option does to the checks a VM already runs

**Table:** How each option meets the checks on what a VM runs

| Check | 1. Fetch at the commit | 2. Ship in the image | 3. Apply at the next digest | 4. Leave |
| --- | --- | --- | --- | --- |
| What proves the files root runs | A commit id in a record, which proves nothing about `main` | The attestation the pin step checks, over an image that holds each file | Each file's SHA-256 in the launch template, read from the digest's commit on `main` by a job that runs `main`'s head | Each file's SHA-256 in the launch template, from a checkout of `main`'s head |
| A release changes only at a session's start | Holds | Holds for the files the image carries, and the files kept on the VM change at a refresh | Holds for the release, and the files change at a refresh | Holds for the release, and the files change at a refresh |
| A pin back to an earlier digest | Fetches the earlier commit's files | Installs the earlier digest's own files, unless, once [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds the fifth rule's floor, the pin was written after it rose and names a digest older than it, or the install refuses its layer under the third rule of [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold), which pages | Applies the earlier digest's files on shadow's VM and paper's at once, unless the digest is blocked, is older than the floor, has no deploy or promotion record in the environment, or its launch files differ from `main`'s head, which applies nothing and pages | Meets the newer files, unchecked |
| A replacement VM mid-session | Fetches again, so needs GitHub then | Installs the day's plan's release | Gets the template's files, which match the pin except on the sessions that page at their start | Gets the template's files, which match the session's start |
| Routes to paper's broker key | A new one: whoever writes a record points root at any commit | A compromised image also gets root, the VM's role and every worker's credential, beyond execution's credential it reaches without option 2. Whoever writes paper's pin (the owner, the promotion or an operator session) also chooses each container's confinement and the code that root runs for it, among attested digests the environment holds a record for, and once [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds the floor, no pin written after a confinement fix raises it names a digest older than it | Whoever writes paper's pin (the owner, the promotion or an operator session) or its handover (the promotion) now also chooses which host files root runs, among attested commits on `main` no older than the floor, beyond the image chosen today. The VM change role gains a read of shadow's blocks across accounts, and so does paper's drift check role | Unchanged |

GitHub serves a commit of any fork through the parent repository's URLs, as [Truffle Security's report](https://trufflesecurity.com/blog/anyone-can-access-deleted-and-private-repo-data-github) shows. So option 1's commit id needs each file's hash from an attested source, and that source is the attested image, as under option 2 or option 3's comparison.

##### What each option costs

1. **Fetch at the commit.** The price is a weaker proof of what root runs than today, a new route to paper's key, and a fetch from GitHub at every session's start. Option 2 gets the same pairing for the files the image carries through a check the VM already runs, so option 1 is never the better choice.
2. **Ship in the image.** The price has the five parts that [Why option 2, with the units and code in the image](#why-option-2-with-the-units-and-code-in-the-image) lists. With each container's confinement kept on the VM instead, it would have removed no wait in the 30 days.
3. **Apply at the next digest.** The price is six guarantees to build and drill, which [this section's version at `8b79337`](https://github.com/l3a0/ithildin-runtime/blob/8b7933736c4c96ea4494252bb986655e2e66beba/docs/architecture/07-deployment.md#what-applying-each-vm-at-its-pins-next-digest-must-hold) states, and five more parts.
   1. Both VM jobs, the promotion's checks, the drift check, shadow's deploy and paper's rollback by hand change.
   2. A start outside GitHub's schedule for paper's VM job, the promotion's second run and each closing check, whose credential holds everything GitHub's actions permission allows over the repository, and which can be created only 30 days after every job that can change an AWS account, write a pin or reach paper's broker key checks that its commit is `main`'s head.
   3. A root, a job and a VM change role for shadow's VM, a handover for paper, a floor in a tracked file, and reads of shadow's blocks across accounts by paper's VM change and drift roles.
   4. Whoever writes a pin also chooses root's host files, among attested commits on `main` no older than the floor.
   5. Each merge to a file the launch template is built from stops a VM apply until the digest the job applies contains it.
4. **Leave.** The price is the lost nights and unpaired paper sessions measured above, and a refresh of paper's VM on every host-file merge, each of which can fail and hold the promotion until a person clears it.

Every option refreshes shadow's VM on each host-file merge, except that option 2 with code in the image skips the merges that change only what the image carries. Each new shadow VM costs a redrill of `stored-halt`, `supervisor-restarted`, `switch-cancel-late` and `move-flag` until [#505](https://github.com/l3a0/ithildin-runtime/issues/505) records the host files' commit in a drill record, as [Which shadow record carries each page's path](../halts-and-drills.md#which-shadow-record-carries-each-pages-path) says.

##### Why option 2, with the units and code in the image

The first metric is how many of the replayed weekday nights paper's promotion loses to the host-file check. The table gives the replay from 2026-12-07 to 2026-12-11, and the paragraph after it gives the reasons.

**Table:** Weekday nights from 2026-12-07 to 2026-12-11 that each option loses where the promotion waits for shadow to be healthy on a digest, which it no longer does, and the merge behind each

| Option | Nights lost | What causes them |
| --- | --- | --- |
| 4, leave as it is | 3 on either schedule: 2026-12-09, 2026-12-10, 2026-12-11 | `9dc61a1f`, `8a7f3b70`, `81b24de5` |
| 3, apply at the next digest | 1: 2026-12-08, or at least 3 on GitHub's schedule as it fired, adding 2026-12-10 and 2026-12-11 | `f0fe6242`, a launch-file merge, and one promotion run in each of the other two windows |
| 2, ship in the image, with units and code in it | 2 or 3: 2026-12-10, 2026-12-11, possibly 2026-12-09, or 2 on GitHub's schedule as it fired | `81b24de5`, `b486f896` |
| 2, with each container's confinement kept on the VM | 3 on either schedule, the same as option 4 | `9dc61a1f`, `8a7f3b70`, `81b24de5` |

Under option 4 the replay loses 3 of the 5 weekday nights under that wait, even with both changes in place, so leaving things as they are did not remove that wait, and a failed publish costs nights with no such wait too.

Option 3 would have lost none of those three, because paper's VM would have applied the host files of the digest the promotion took, on each night its job ran between two runs of the promotion. A night the job does not run between two runs of the promotion pages and is counted. On GitHub's schedule as it fired, the promotion ran only once in the windows of 2026-12-10 and 2026-12-11, at 11:57 and 12:13 UTC, so option 3 would have lost those two nights as well unless something other than that schedule started its second run. Option 3 would have lost a different night, 2026-12-08, because `f0fe6242` changed paper's `vm.tf` at 09:59 New York time, during the session that ran `1e7e4cf3`'s digest. The rule that a launch file differing from `main`'s head stops the apply then holds it, so option 3 loses 1 of the 5 once the promotion's second run starts outside GitHub's schedule, and at least 3 on GitHub's schedule as it fired, more if paper's job also missed the window, since when it would have fired on that schedule is unmeasured.

Option 2 with code in the image would have lost 2 for certain and possibly 2026-12-09, because `81b24de5` and `b486f896` changed the failure handler or its unit, which stay on the VM. `81b24de5` merged at 22:48 UTC on 2026-12-10 and its publish run failed, which costs 2026-12-10 and 2026-12-11. `b486f896` merged at 01:14 UTC on 2026-12-10, inside the window of 2026-12-09. On GitHub's schedule as it fired, that window's first promotion run came at 01:03 UTC, before the merge, so option 2 would not have lost 2026-12-09, and loses 2 nights in all on that schedule. With each container's confinement kept on the VM, option 2 loses the same 3 nights as option 4.

The second metric separates options 2 and 3: what a compromised image reaches, and what a pin write chooses. Under option 3 a compromised image reaches its own containers' roles, execution's among them, and no more. Under option 2 with code in the image it also reaches root, the VM's role and every worker's credential. Both options widen what a pin write chooses, because whoever writes a pin, an operator session among them, also chooses which host files root runs. Option 3 bounds the choice to attested commits on `main` no older than the floor, which each fix to the host's confinement raises in its own pull request. Option 2 bounds it to attested digests the environment holds a deploy or promotion record for, whose image carries a release's layer the VM's layer reads, and no pin written after a fix to a container's confinement raises the floor names a digest older than it, once the floor is built, as the fifth rule of [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold) says.

Option 2 with each container's unit and the code that root runs for it in the image is the choice, for three reasons.

1. Under a promotion that waits for shadow, it loses 2 or 3 of the 5 nights, and 2 on GitHub's schedule as it fired. The promotion waits for no session now, so it and leaving things as they are each lose 2, and this reason no longer separates the two. Option 3 loses 1 only with a start outside GitHub's schedule, whose credential can exist only 30 days after every job that can reach paper's key checks `main`'s head, and at least 3 until then. Option 4 and option 2 with the confinement kept on the VM each lose 3.
2. It adds no credential, no start, no handover and no check of `main`'s head in every job.
3. Every environment's host files move with its release in the one step that writes its pin, a rollback and live's hand step included.

Its price has five parts.

1. A compromised build step reaches root on every VM, the VM's role and every worker's credential, beyond the containers' roles it reaches without option 2. A pin back does not remove it, so recovering replaces every VM and renews every credential the VM's role reaches.
2. Whoever writes a pin, an operator session included, also chooses each container's confinement and the code that root runs for it, among attested digests the environment holds a record for, and once [#728](https://github.com/l3a0/ithildin-runtime/issues/728) builds the floor, no pin written after a confinement fix raises it names a digest older than it. So a release for which no other digest at or above the floor is one a rollback may write in that environment rolls back only by a revert merged to `main`, which can cost a night, or moves forward, a release running below the floor moves only forward, and a promotion below the floor is refused, at the price the fifth rule states, which can be days where a publish or deploy fails.
3. While option 2 is in force, no pin goes back past option 2's first release, and undoing option 2 itself moves the release's files back into the VM's layer, which a VM apply installs.
4. A redesign of how the VM starts its services, under the rules above. While paper has a registered sample open, each refusal and the undo are drilled on shadow before paper's switch turns on, and the floor's refusals, the page of a session started below the floor, the promotion refusal's page and its revert are drilled before paper takes its first confinement fix.
5. A new or retired container, or a change to a file kept on the VM, still needs a VM apply, so it can still cost a night, as `81b24de5` did and `b486f896` possibly would have.

#### What the provisioning step writes, and in what order

The provisioning step is `host/ithildin_provision.py`, which also uses the standard library alone. It signs each AWS call itself under the VM's own role, read from the instance metadata service. Its `settings`, `credentials`, `pin` and `hook` commands read the environment's values, its name, deployment, bucket, group, launch hook and parameter path, from `/usr/lib/ithildin/machine.toml`, the file `runtime/units.py` writes from the release's table as `host/<environment>/machine.toml`. They read marketlake's bucket and prefix, which no tracked file holds and which are no secret, from `/etc/ithildin/provision.toml`. [Where the host's files come from](#where-the-hosts-files-come-from) and [Where the VM's image comes from](#where-the-vms-image-comes-from) say how Docker, the verifier, both scripts and those files reach a VM. Eight units run it on each environment on AWS, a ninth runs it on paper alone, and none of them runs on CI's one machine.

1. `ithildin-settings.service`, once a boot, writes each container's settings file, the host's settings, and the files holding the push topic's address and the dead-man check's ping address, which it reads from Parameter Store. It also writes the VM's instance id, from the instance metadata service, to `/run/ithildin/host/instance`, root's alone, which execution's unit reads at each start, and it fails on an id of any other form. Every worker's file and the forwarder's name `heartbeat`. The supervisor's names none, because its unit mounts no heartbeat folder. It also reads the group's scaling activities with `DescribeScalingActivities`, up to 5 pages of 100, for the one whose description is this VM's launch, and writes the supervisor's own folder a `launch` file of the instance id and one word: `refresh` where that activity's cause says the launch was in response to an instance refresh, `other` for any other cause, `unfound` where no activity names the launch, and `unread` where the read failed. The supervisor counts every word but `refresh`, and a file that is missing or of another form, as an unplanned replacement, so a failed read never fails the step and never reads as a deploy. The VM's role holds `autoscaling:DescribeScalingActivities` for this read alone. AWS's [service authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonec2autoscaling.html) lists no resource type and no condition key of its own for that action, so the grant cannot name the group. It names every resource and holds the call to `us-east-1` with the global key `aws:RequestedRegion`. Each environment has an account of its own, so the read reaches only that environment's groups, and an activity names no secret.
2. `ithildin-firewall.service`, once a boot after Docker starts, lets only root reach the instance metadata service, and drops traffic from Docker's bridges to the service's two addresses and to no other link-local address, because data, execution and monitoring ask `169.254.169.123` for the time.
3. `ithildin-clock.service`, once a boot after the settings step and beside the firewall step, makes Amazon Time Sync at `169.254.169.123` chrony's one source, and waits up to about two minutes for chrony to report the clock synchronised to it, as [The time servers](03-context-and-scope.md#the-time-servers) says. The hook requires it, so at a launch a VM whose clock never synchronises is never put in service, and the clock step pages why. At a reboot that is no launch, the run starts all the same and the runtime's own clock check halts each decision the clock would misdate, and the hook's release checks do not run, so the pin check alone pages a release that fails them.
4. `ithildin-credentials.service` assumes each process's role and writes that process's user a credential file only that user reads. Its timer runs it every 15 minutes, against one-hour sessions. A failure that repeats each run pages once an hour, and a run that writes every file clears that hold, so the next failure pages at once. A client reads its file again every 5 minutes and trusts what it read for 15 more, so after one failed run a file still holds 30 minutes, past the 20 a client may sign with it. `tests/test_provision.py` holds those values together.
5. `ithildin-pin.service` resolves the run's release into the pin file at each start of `ithildin.target`: the day's plan's release where the day's run has a plan, and the pin otherwise. Beside the pin file it leaves whose strategies the run runs, and the bundle where one is named, as [How the host reads the strategies' pin](#how-the-host-reads-the-strategies-pin) says. It admits a digest only where its attestation names `.github/workflows/sign.yml` on `refs/heads/main`, the environment holds a deploy or a promotion record for it, and no block record names it, as the fourth of [The rules that keep the environments apart](#the-rules-that-keep-the-environments-apart) says, then pulls the image. It refuses an image whose Ubuntu release differs from the host's, because the forwarder reads the host's journal with the image's own `journalctl`. It reads the image's `/etc/os-release` from a container it creates and never starts. Then it removes every other image of the runtime, which Docker refuses for an image a container still uses, so a VM that lives across many merges does not fill its disk. It is part of `ithildin.target`, and the supervisor's and the forwarder's units require it, so no run starts on an unchecked digest, and a restart mid-session keeps the run's pin. On a VM that runs the release's layer, it reads and installs that layer from the image before it writes the pin, as [Which environments take the release's layer from the image](#which-environments-take-the-releases-layer-from-the-image) says.
6. `ithildin-hook.service`, once a boot, makes the same checks, the pull, the release check and the removal, writes no pin, and completes the group's launch hook. A boot that is no launch finds no hook waiting, which passes. A reboot whose release fails the checks pages from this unit too, beside the pin check's own page. On a VM that runs the release's layer it also reads that layer, and installs nothing. It reads the strategies' pin too, on every VM. A new VM whose layer is refused, or that cannot read the strategies' pin, abandons its launch hook and pages. On a reboot this unit pages nothing for either, because the pin step pages a refused layer with the step at the broker, and the units page a missing answer.
7. `ithildin-shipper.service` runs from boot to shutdown, outside the run, as its own user in the `systemd-journal` group. Its `ship` command reads the host's journal after its own saved cursor and writes each platform unit's lines to the environment's log group `/ithildin/<environment>/host`, under the shipper's own role, as rule 5 of [A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault) says. It runs from the VM's host files rather than from the release, so a change to it reaches a VM through the VM's own rollout, like the other seven. Each failure pages as any unit's does, a repeat within the hour held, and a shipper that fails a fourth time in a day stays down until the next morning's start or boot starts it again, and a VM that ends before then takes the lines not yet shipped with it. Told to stop, it alone gets the signal, so its journal reader runs on while it writes what the journal holds, up to 10,000 lines or 20 million characters. Lines the group refuses go to the environment's bucket instead, and the shipper on any VM sends them later.
8. `ithildin-ended.service` runs from boot to shutdown, outside the run. Every 20 seconds its `ended` command reads the group's newest 100 scaling activities with `DescribeScalingActivities`, which the settings step reads too, and writes the instance id of each VM whose termination reads `Successful`, one a line, to `/run/ithildin/own/execution/ended`. Execution's containers mount that folder read-only and no other container does, so execution can tell that a VM which claimed a send stage has gone, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says, and its role gains no permission. A read that fails leaves the last list standing. Once none has succeeded for 10 minutes the unit fails, which pages, and it starts again 30 seconds later each time. It writes a line to the journal only when the list changes or the reads start to fail.
9. `ithildin-release-replay.service`, on paper alone, runs its `release-replay` command first at each start of the night. It checks the release paper's pin names as the pin step does, writes the digest to the replay's own file, and where the night's work is done removes that file and ends the VM. It leaves the strategies' answer beside that file as the pin step does, from the strategies' pin alone. The night's work is done for one release and one bundle, so a bundle that moves under the same image is replayed again.

Each but the settings step pages its own failure through the host's `OnFailure` handler, with the step's own last line that is not an alarm, in the run that failed, which says why, and each but `ithildin-ended.service` has a start limit. That unit never stays down, because without it a send stage an ended VM claimed waits for a person. A failed pin check's page says to stop the run and start it again, because starting the pin check alone starts none of the units that require it. It ends with the step at the broker, because no unit of the run started on that VM to serve a cancel. A failed clock step's page says to clear its failed state with `systemctl reset-failed` and restart the launch hook, because starting the clock step alone starts no hook. The settings step's failure cannot page, because the push topic's address is what it failed to write. So the session-ready check, which `infra/shadow` holds beside the VM group, catches a VM that never gets that far before a session, and the dead-man check catches one that reboots into that failure during one.

#### What each container may reach

Each container runs as its component's own user, with every capability dropped, a read-only root, no way to gain privileges and `--init`, so a signal reaches its process. None shares the host's network, process ids or IPC. Each user has a fixed id from `host/<environment>/sysusers.d/`, from 60101 for the supervisor to 60109 for the forwarder, because `docker run --user` resolves a name inside the image, not on the host. Two instances of a component share its user, because they share one role and one credential file. Every `docker run` passes `--pull never`, so a unit runs only an image the host has already pulled and verified, and a supervisor that writes a release file can name no image the host lacks. It can still name an earlier digest the host keeps for a rollback, which each worker's check of its own release against the plan's catches. The unit reads that file as root, through the host script's `digest`, in one open that refuses a link, never waits on a pipe and reads only a regular file, at most 100 bytes, holding `sha256:` and 64 lowercase hex digits. On anything else it ends with 2, which no unit restarts. A check by name before a read by name would leave the supervisor a moment to swap another file in.

**Table:** What each container mounts, and how

| On the host | In the container | Which containers | How |
| --- | --- | --- | --- |
| `/run/ithildin/own/<component>` | `/run/ithildin/own` | Each its own component's, which holds its settings file and its credential | Read-only |
| `/run/ithildin/beat/<unit>` | `/run/ithildin/beat` | Each worker instance and the forwarder | Read-write, by that user alone |
| `/run/ithildin/pin` | The same | Every container but the overnight replay's | Read-only |
| `/run/ithildin/release-replay` | `/run/ithildin/pin` | The overnight replay's, on paper alone | Read-only |
| `/run/ithildin/release` | The same | The supervisor, which alone writes it, and every worker, which reads it | Read-write for the supervisor, read-only for the workers |
| `/var/lib/ithildin/mirror` | The same | Data's instances | Read-write |
| `/run/ithildin/stops/ithildin-execution@<n>` on a VM that installs every host file, and the whole `/run/ithildin/stops` on one that runs the release's layer | The same | Execution's instances, which read the stop records of their own instances. Each instance's folder there is root's and that component's group's alone, so execution reads only its own | Read-only |
| `/run/ithildin/state/ithildin-monitoring@<n>` | `/run/ithildin/state` | Each monitoring instance its own | Read-write, so it outlives a restart and not a reboot |
| `/run/ithildin/state/ithildin-release-replay` | `/run/ithildin/state` | The overnight replay's, on paper alone | Read-write, and the host reads its `done` file as a plain file of at most 200 bytes |
| `/run/ithildin/forwarder` | The same | The forwarder, and monitoring through the forwarder's group, which holds monitoring's user alone | Read-write for the forwarder, read-only for monitoring |
| `/var/log/journal` | `/run/ithildin/journal` | The forwarder, through the journal's own group, so it can read every line on the host and keeps a runtime unit's alone. A journal of the runtime's own, with `LogNamespace=`, would narrow that, and is a follow-up. It would need `SplitMode=none` in settings of its own | Read-only |
| `/srv/ithildin/store` and `/srv/ithildin/pipes` | The same | Every container but the forwarder, on the `ci` row alone | Read-write |
| `/srv/ithildin/lake` and `/srv/ithildin/lake-live` | The same | Data's instances, on the `ci` row alone | Read-only |

Each container runs attached in its unit's process, so its standard error reaches the journal under its own unit, and `--log-driver none` keeps a second copy out of Docker's own log. Docker's journald driver would instead record every line under `docker.service`, and the forwarder would page none of them. Each unit names its container, removes a leftover of that name before it starts, and stops it by name, because a `docker run` client that systemd kills leaves its container running, and the restarted unit would start a second copy beside it.

#### What limits a unit's restarts

Each unit carries four of systemd's restart settings.

1. `Restart=on-failure`, which restarts an exit by a signal too, since `docker run` then ends with 128 and the signal's number.
2. A `StartLimitBurst` of N + 1 for a cap of N restarts, because the burst counts the first start.
3. A `StartLimitIntervalSec` of a whole day, since systemd's default of ten seconds would never reach the limit for a process that crashes once a minute.
4. A `RestartSec` of 15 seconds, long enough to ride out a short restart of the Docker daemon rather than spending the whole burst in a second.

The supervisor's unit also carries `RestartPreventExitStatus=2 3 4 5 6 8`, each worker's but execution's `RestartPreventExitStatus=2 6 8`, and the forwarder's `RestartPreventExitStatus=2 8`. Exit 8 is a restart [the container's restart switch](#what-a-containers-restart-switch-refuses) refused. The other codes are there because a restart into the same setting, halt, stall, failed hold, plan, refused strategy bundle or strategy file that does not load raises the same alarm again and spends the day's restarts. The forwarder's unit carries `Restart=always` in place of the first setting, so a SIGTERM systemd did not send, such as `docker stop`, which its 143 counts as a clean end, still restarts it, with no page, and spends one of its restarts. systemd restarts no unit it stopped itself, so the evening's stop leaves it down.

**Table:** Each unit's cap of restarts a day

| Unit | Cap N | Why |
| --- | --- | --- |
| The supervisor, data, alpha, cost, risk, portfolio construction, the forwarder and the watchdog | 3 | A process that crashes three times in a day has a fault a restart does not fix, and three restarts ride out one restart of the Docker daemon |
| Monitoring | 2 | Each start of monitoring is a new instance whose store outage pages up to 27 times a session, the row on pages a day's figure. Two instances of three starts each page at most 162 times, under the push server's 75% warning of about 187 a day, as [the row on pages a day](../halts-and-drills.md#alarms-of-the-alert-channel) says. The host's handler pages from the same address, as [How a failure reaches the owner](#how-a-failure-reaches-the-owner) bounds |
| Execution and `ithildin-ended.service` | None | Each keeps on past any cap, as the next subsection says |

A cap reached late never refuses the next morning, because the start timer's service first runs `systemctl reset-failed` on every `ithildin-*` unit, which also clears its count of starts.

#### Which units have no start limit

Execution's units, `ithildin-ended.service`, and capture's once this platform runs it, are the exception under [A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault): they have no start limit. `systemctl show` still gives such a unit systemd's default burst of 5, so the failure handler reads the limit's interval beside it, and an interval of 0 means no limit. Execution's and capture's use a growing delay, and `ithildin-ended.service` starts again after 30 seconds each time. Execution's also come up halted past 3 restarts of that instance on its boot in a session and restart on any exit until the stop timer stops the run's units, a clean one included, so something always serves a cancel. Capture never halts. Execution's units carry `Restart=always`, `StartLimitIntervalSec=0`, and a delay that starts at `RestartSec=5s` and grows over `RestartSteps=6` to `RestartMaxDelaySec=30s`. So a crash loop restarts six times in its first 72 seconds and 120 times an hour once the delay reaches 30 seconds. The handler pages it once and again each hour while each read of its state gets the same answer, as [How a failure reaches the owner](#how-a-failure-reaches-the-owner) says. It pages at once, naming the step at the broker's own site, when a start that served no cancel fails: one that could not confirm its image's digest, one that found no plan or strategies it can run, or one past 3 restarts, which had come up halted. The two back-off settings need systemd 254 or later, and the VM's Ubuntu 26.04 and CI's `ubuntu-26.04-arm` runner both carry 259. `Restart=always` also restarts a clean exit, such as execution's once the run's stop is stored, after a delay of 30 seconds at most and with no page, until the stop timer stops the target. The maximum delay is 30 seconds because design.md asks that it, plus the time from a start to serving a cancel, sit below monitoring's kill switch deadline of 2 minutes, which leaves a start 90 seconds to serve one. The alarm on a slow start fires once a start's wait to serve the kill switch passes 60 seconds, which with the 30-second maximum passes 90 seconds, 75% of that deadline. The slow start's row under [Alarms of the supervisor and the commands](../halts-and-drills.md#alarms-of-the-supervisor-and-the-commands) says which starts it covers. A start that serves stores how long it took under `runs/<deployment>/<run>/execution/instances/<container>/starts/`. [#649](https://github.com/l3a0/ithildin-runtime/issues/649) built both.

#### How the host catches a frozen worker

A watchdog on the host watches each worker's local heartbeat file with the kernel's file change events and kills a worker's container whose file is thirty seconds stale, because systemd's own watchdog cannot see a process inside a container. A heartbeat file exists only while its unit runs: the unit's start writes a fresh one, which starts the count, and its stop handler removes it. The watchdog kills only a unit systemd reports as active, so it never kills one that is stopping, and counts its kill as a beat, so it kills again only after another thirty seconds. It runs as a unit with its own cap and `OnFailure` handler, and tells systemd it is alive each second, so systemd's own watchdog kills and restarts a watchdog that froze, which pages. A kill ends the container with status 137, which the page names as one cause, since an out-of-memory kill gives it too, and `journalctl -u ithildin-watchdog` names each container the watchdog killed. The worker's receive loop touches that file only while every busy handler is making progress. A worker that holds a halt or a capture S3 has not stored, whether it is still receiving or has stopped, touches it whatever its handlers do, as [How a component learns of a change](../design.md#how-a-component-learns-of-a-change) says, so a hung handler there is not killed until S3 stores what it holds.

#### What happens when a container fails or is killed

The flowchart below draws a unit that has a start limit. Each unit's stop handler, `ExecStopPost`, runs on the host and records why the container stopped, for the restart record [Each blob names what made it](../design.md#rule-5-each-blob-names-what-made-it) describes. It first removes the container with `docker rm --force` and asks `docker inspect` whether Docker still holds it. It then writes the unit's result, its exit code, systemd's invocation id of that start, its count of restarts, whether the container is removed and the last 40 lines of that start's journal, which hold the end of the container's error output, to `/run/ithildin/stops/<unit>/`. The record says the container is removed only where both answers say Docker holds no such container, so a record of a container a hung Docker left running says it is not. Each of the two calls is given 20 seconds, and `timeout` kills a call 5 seconds after that, so both fit inside the shortest stop timeout of any unit, the forwarder's 60 seconds. A Docker that does not answer still leaves a record, which says the container is not removed. Execution mounts every execution instance's folder read-only, because the send stage reads it to tell whether another instance's runner is gone, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says. Root owns that folder and each record, and only the component's group reads them, and the handler writes through no link, so nothing the component's user plants there can turn root's write onto another file. Uploading that as the restart record under `restarts/` has no reader yet, so it stays with [#11](https://github.com/l3a0/ithildin-runtime/issues/11). The flowchart leaves out the alarm a restarted supervisor sends, which [How a failure reaches the owner](#how-a-failure-reaches-the-owner) names.

The figure below is a C4 dynamic diagram.

```mermaid
flowchart TB
    fails["A unit's container fails"]
    stale["The host's watchdog kills a container<br/>whose heartbeat file is thirty seconds stale"]
    record["The stop handler, ExecStopPost,<br/>records on the host why the container stopped"]
    limit{"Has the unit<br/>reached its limit?"}
    restart["systemd restarts the unit<br/>after RestartSec"]
    alarm["The OnFailure handler pages that the unit<br/>reached its start limit, with the reason"]
    fails --> record
    stale --> record
    record --> limit
    pages["The OnFailure handler pages that the unit restarts,<br/>once, and again each hour it goes on<br/>while each read gets the same answer"]
    limit -->|"no"| pages
    pages --> restart
    limit -->|"yes, so the unit fails"| alarm
```

#### How a failure reaches the owner

An `OnFailure` handler on the host sends its alarm, with the reason, to the environment's push topic when any unit, or the Docker daemon itself, fails or reaches its limit, so a failure no container can see still reaches the owner. systemd starts the handler on every failure, a restarted one included, because no unit sets `RestartMode=direct`. The page's title says which outcome it is.

1. The unit failed and restarts.
2. It failed and stays down.
3. It did not start and stays down.
4. It reached its start limit.
5. It failed and its state could not be read.
6. For the credential writer, it failed, or did not start, and its timer runs it again.
7. For shadow's evening step, it failed, and its timer tries again every 10 minutes from 18:40 until its last try at 21:40 New York.
8. For paper's overnight replay, it failed or did not start, and its timer tries again every 15 minutes while the VM is up, until the last try at 07:00 New York.
9. For the last send of waiting pages, it failed, so an alarm line may have paged nobody.

A unit did not start where a unit it requires failed, is restarting after a failure, or did not start itself, so systemd ran nothing of it and left it inactive rather than failed. The handler calls a unit that reads inactive one that did not start only where it finds such a unit it requires. Its page names that unit and quotes no line or result of the earlier run. The pin check, and the supervisor and forwarder that require it, give the run's stop and start as the remedy, since starting one alone starts no run.

A crash loop pages once an hour while each read of its state gets the same answer, by the host's own rule, so it cannot spend the push server's daily limit. The rule is the host's own, beside the forwarder's pager, because the handler must page when the image or the forwarder is what failed, and it times on the monotonic clock.

1. The first failure of a unit in a run pages.
2. A unit that fails and restarts again pages again only an hour after its last page, so execution's crash loop pages once an hour for each instance rather than once a restart. A unit whose state could not be read is held the same way, since it may be restarting. Only an exact repeat of the last page is held, so a unit whose reads switch between answered and unread pages on each switch. A unit that stays down, did not start or reached its limit is never held, because it fails again only after a person or a timer starts it, and each such failure is news. The credential writer, shadow's evening step, paper's overnight replay and the last send of waiting pages are the exceptions. The timers of the writer and the replay run them again every 15 minutes, and the evening step's every 10 minutes, and systemd starts the last send again each minute, so their repeats are held as a restart's are.
3. A new outcome pages at once, such as a unit that restarted and then reached its start limit. The handler reads the unit's state again after each page and pages once more where it changed meanwhile, because systemd merges a failure that comes while the handler still runs into the run already going.
4. The morning start clears what was paged, so the next run's first failure of each unit pages again.

So, while systemd gives its state, a unit with a cap of N pages at most N + 1 times a run without a start by a person for its own failures, once for each restart an hour or more after its last page and once at its limit, and once more for each start by a person that fails again, beside the forwarder's and monitoring's pages, which share its address. None of the three counts the others, so the push server's 75% warning counts only the forwarder's and monitoring's pages. The handler reads the push topic's address from the file the host's settings name and tries three times. A page all three tries fail is written only to the handler's own journal, where the forwarder pages nothing, since the handler is not a runtime unit, so the dead-man check and the next failure's page are what remain. Counting the handler's pages with the others, and marking its refusals as the forwarder does, are a follow-up. A host unit pages only through this handler, so the watchdog's unit, the timers' services, the boot's and the provisioning step's units each name it. One restart of the Docker daemon fails every container's unit at once, so it pages once for each unit. A component that reaches its restart cap adds the one page [What reaching a component's restart cap does](#what-reaching-a-components-restart-cap-does) gives it, and each fault of that check adds one page per failure.

#### What reaching a component's restart cap does

A component the order path depends on can crash-loop across its two instances while each instance stays under its own unit's limit. So the same `OnFailure` handler also counts each component's restarts across its instances, and halts trading for the session when a component the order path depends on reaches its cap, as [Automatic restarts: what reaching the cap does](../design.md#automatic-restarts-what-reaching-the-cap-does) asks. It reads `/usr/lib/ithildin/caps.toml`, which `runtime/units.py` writes for each environment beside the units, and which names each capped component's cap, its class, its units and the exit codes its units do not restart, the environment's accounts, which a page names to pull, where the run's halt is stored, the number of restarts on its boot in a session past which an execution instance's next start comes up halted, each instance counting its own, and the step at the broker's own site that a page on a failed execution start names. On a VM that runs the release's layer, the table is two files. The VM's part, at that path, names the environment, its accounts, its step at the broker and its `[counts]`. The release's part, at `/usr/local/lib/ithildin/caps.toml`, names each cap, class and exit code, each unit with no instance number and the most instances the release allows. The handler checks each value of both against its range and the counts against the most, names one unit per instance the counts give, and reads the cap as unchecked where either part fails, as [Which environments take the release's layer from the image](#which-environments-take-the-releases-layer-from-the-image) says. Its step at the broker is then still the VM's own. Each time a unit fails, the handler takes five steps.

1. It does nothing while `ithildin.target` is not active, so the stop timer's stop and a unit a person runs outside the session count nothing, or for a unit no component in the file names, such as execution's. A file it cannot read pages for every unit that fails during the session, since it cannot tell which units it names.
2. It adds the restarts systemd ran of each of the component's units this session, counting one that waits on its `RestartSec`, which systemd 259 has not yet counted, and never more than a unit's own limit, since systemd 259 counts the restart its limit refused.
3. The cap is reached when that sum passes N, or when no instance runs and one is down. An instance is down only when it failed on an exit its unit would restart, so a clean end, a stop by the timer or a person, and an exit on a code the unit does not restart, which keeps the outcome [what a person runs](../what-a-person-runs.md) gives it, are neither restarts nor instances down. Exit 8, a restart [the container's restart switch](#what-a-containers-restart-switch-refuses) refused, is not among those codes: the unit does not restart, and it reads as down. The supervisor is the other exception: a person's stop of it mid-session ends it on exit 7, which its unit restarts after a SIGTERM from outside systemd, so that stop reads as down and reaches the cap, which steps 4 and 5 and the faults below then handle as any other. One instance at its own limit while the other runs reaches nothing, and pages as the subsection above says. One at its limit while the other ended cleanly or on a code its unit does not restart leaves none running, and reaches the cap. Instances that all ended that way reach nothing. A cap reached after the supervisor has exited 0, which it does once the run's stop is stored or on a day with no ping due, halts nothing, since the session is over.
4. A component of another class, the forwarder or the watchdog, pages and stays down, as before. For a component the order path depends on, it creates the run's cap record at `runs/<deployment>/<run>/caps/<component>.json`, naming the count, the cap, how many instances still run and the unit's last exit, then the run's halt at `runs/<deployment>/<run>/halt.json`. Each is created only where absent, so a halt the run already holds stands, and the cap record still names the component beside it. The run is the one the release file of this boot names, which the supervisor writes.
5. It pages that trading halts, naming the component, its count and its last exit, and whether its instances still run. A record under `/run/ithildin/host/alarms/`, which the morning start clears, then holds back a second halt and page in that run.

A fault in any step, such as a caps file that cannot be read, no release file of this boot, a store that refuses the write, or a fault the check did not foresee, pages the owner to pull the kill switch on each account of the environment, naming the `ithildin switch pull --account` to run, and writes no record, so the next failure tries again. The handler checks the cap before its page, so a slow push delays no halt, and again after it, for a failure systemd merged into its run. The second check tries the store again and sends no page the first one sent, and a check that breaks still lets the handler's own page go out. Host settings the handler cannot read leave it no address to page, so it stores the halt all the same and writes why to its journal. Its unit's `TimeoutStartSec` of 600 seconds leaves room for both checks and the page on AWS, each tried three times.

The run's halt then works as any other. Execution's controls refuse every new order while it exists and its cancels still go out, the supervisor stores no stop after it, and the next session's start holds every strategy until the owner runs `ithildin halt clear`. `ithildin halt explain` names each cap record beside the run's halt, and every `ithildin halt clear` on the account refuses while the newest run from yesterday on, in UTC, up to today, holds a cap record, naming each component. The component stays down until the next morning's start clears its count, or until the owner restarts it by hand on the VM, which the operator cannot reach, so a clear waits for the next session's start, and on shadow, where an order on the close rested, for that session's first decision, as [Clearing a hold waits for the match](06-runtime.md#clearing-a-hold-waits-for-the-match) says.

On AWS the handler writes as the VM's own role, through the instance metadata service that only root reaches, with `If-None-Match: *` on each write as the bucket requires. That role's own statement `CreateARunsHaltAndItsCapRecords` in `infra/modules/bootstrap/roles.tf` creates a run's halt and its cap records, under the patterns the role table above gives, where `?` and `*` also match `/`, and nothing more of the runtime's: the handler writes no journal entry and no release, and the bucket refuses it a rewrite or a delete under `runs/`. The VM's role also assumes each process's role, to hand each container its credential, and the supervisor's among them creates journal entries, so root on the VM can reach a `clear` on an account whose hard caps let an entry alone release a halt, as shadow's and paper's do. That reach stands, since root on the VM already holds every process's credential, so the handler adds none. The price is that a host taken over can clear a halt on shadow and paper. On live an entry alone releases nothing without the owner's release blob, which no runtime role writes. No process's role serves in its place. The stage workers' roles create only their own stage's blobs, execution's holds the broker's key, monitoring's creates journal entries, and the supervisor's creates a run's plan and stop and journal entries too, so lending any of them to the handler would let it do more than add a halt. Shadow's and paper's bootstrap, which the owner applies by hand, takes the statement before the first session that runs this handler. Until then the bucket refuses the write, and the page says the halt could not be stored and to pull the kill switch. On CI's runner the handler writes to the folder `/srv/ithildin/store` in place of the bucket, as the containers there do.

#### What stops the units after the run's end

A timer stops `ithildin.target` after the run's end, behind the supervisor's own stop, waits until each of its units has stopped, then removes the run's local release file, and fails and pages where a unit still runs past its bound, or keeps that file and fails where systemd cannot say which units run, and a unit stopped that way stays down until the next day's timer starts the target. The forwarder takes no SIGTERM of its own, so its unit counts the 143 that `--init` reports for a stop as a clean end, and the stop pages nothing. Execution's units count 143 as a clean end too. Execution takes SIGTERM and ends with 0, but only once its process has started, and its unit restarts it about every 36 seconds from the run's stop to 17:30, so the stop can land in the first seconds of a start. The price is that a SIGTERM systemd did not send, landing in those seconds during a session, restarts execution with no page of that exit. The restart still counts toward the 3 past which execution comes up halted. A start checks that count only once it has the run's plan, so a signal that ended every start before then would bring no page from the host, and nothing the platform runs sends one. The run's end is the later of the close and the plan's last ping-only entry, so on an early close the units run until after the full day's ping, and on a weekday market holiday until after its ping. The supervisor stalls the run an hour after that, by `STALL_AFTER_CLOSE`, so 17:00 on a full day, and the stop timer runs at 17:30, half an hour later, which `tests/test_host_units.py` holds against every day of the session table.

The forwarder stops with the run, so an alarm line written in its last seconds would wait for the next morning's forwarder. The VM ends before then, and its journal with it. So the stop's last act is to start `ithildin-last-pages.service`, which pages every line still waiting and ends. Each of shadow's evening tries does the same.

The push server can refuse a page, so the unit keeps trying.

1. It offers a refused page again every 5 seconds, and goes on to the next line only once that page has gone.
2. After 90 seconds with a line left, it fails, and the host's handler pages that. A push that hangs ends the unit as a failure too, at 95 seconds.
3. Having sent what waits, it sends a page of its own where the run's forwarder had a push refused, because that forwarder went on to its next line and the page is not sent again. That page sends the owner to the log store. It is offered again like any other, and counts as sent only once the push server takes it. A refusal before the day's last ping has withheld a ping too, so the owner hears of that one twice.
4. systemd starts it again a minute after each failure, from the first line that has not gone, for as long as the VM is up. That is until 22:00 on shadow. On paper it is until 08:00 the next morning, because paper's VM does not end itself while this unit is still at work. Where a push arrives and its answer is lost, the page goes out again on each try, and the count of the day's pages includes none of them.

Two gaps stay, and [#795](https://github.com/l3a0/ithildin-runtime/issues/795) holds both. The log shipper still writes each such line to the log store, where `ithildin alarm explain` reads it.

1. **A push server that refuses every page until the VM ends** loses those pages, and the host's own page goes the same way. The next morning's VM knows nothing of it, so the dead-man check does not go down for it. A halt among them still reaches the owner, because the bucket holds it, and the next session's start holds the strategy and pages.
2. **A line the log shipper writes after the last send** pages nobody, such as in the minutes before a stop, or on a VM started at night or at a weekend, whose run never started.

A VM that boots outside the morning's start, such as a replacement the group starts, starts `ithildin.target` when the time falls on a weekday between 09:00 and 17:30 New York time, so its supervisor reads the run's plan, and starts nothing outside that window. Which release it starts is the pin step's, which [#323](https://github.com/l3a0/ithildin-runtime/issues/323) builds.

### Rule 8: the runtime has a VM of its own

**The runtime has a VM of its own, apart from marketlake's.** The
runtime runs on a VM separate from the one
marketlake's capture daemon runs on, and downloads the parts of the lake its
strategies need. So a run on the runtime cannot starve capture, and a
failure on one VM leaves the other running.

#### When the data worker downloads from the lake

At each decision the data
worker downloads what that decision's lookback names and the mirror lacks.
For the drill strategy's decisions every 20 minutes, from 10:00 to close−20,
that is the previous session's sealed partition once, at the session's first
decision, and at each decision the newest five of the day's segments of each
instrument. Where the manifest lists the day's quotes partitions, it
downloads those in their place and opens no segment. A strategy deciding once a
minute lists the day again and downloads its newest five as each decision comes.

#### How a partition reaches the mirror

For each partition a decision's lookback names, the data worker takes three steps.

1. It downloads the partition from marketlake's bucket into a local mirror.
2. It checks it against the checksum in marketlake's manifest.
3. It reads it through the same bar query.

Each decision checks every file it reads against the SHA-256 marketlake's manifest records, before marketlake's reader opens any of it. A copy in the bucket that differs halts the decision, naming both hashes. marketlake's README publishes that an upload stopped before its `manifest.jsonl` leaves a file newer than its manifest entry until the next night's repair, so the halt names that case, and such a stop halts decisions for about a day. A copy in the mirror that differs is a damaged cache, so it is downloaded again. The manifest itself is downloaded whole for every decision, its bytes matched against the SHA-256 the bucket stored with it, and one that does not end in a newline halts, because marketlake's manifest reader drops a torn last line and still answers. A whole line hidden behind damage inside the file halts too, and so does a manifest SHA-256 that is not 64 lowercase hex digits. The mirror is a copy, so losing it costs only a
download. `data/mirror.py`'s docstring gives each step.

A sealed quotes partition of the decision's own day takes the same three steps,
one key at a time, after every bar is read. Its faults differ from a bar
partition's in one way: the snapshot is stored first, with each partition
linked, and then the decision halts, as
[What the sealed read does with each answer](../halts-and-drills.md#what-the-sealed-read-does-with-each-answer)
says. Its key enters neither the snapshot's `ledgers` nor the bars' cache key.

#### How a segment read before sealing is checked

A capture segment read before sealing is checked by marketlake's reader, which is handed the SHA-256 S3 stored with the object and compares it with the bytes downloaded. marketlake's contract says that digest is the one its manifest records, because S3 refuses the upload otherwise. The bucket's `manifest.jsonl` is not read for it, because only the nightly upload writes that file, and the object's user metadata is not part of the contract. The segments are lake-relative keys under `<prefix>-live/journal/`, beside the lake's own under `<prefix>/`. The read credential covers both, and no more of `<prefix>-live/` than `journal/`, which is all marketlake grants of it. One bucket name and one prefix are configured, and `runtime.data_worker.data_buckets` makes the two buckets from them.

The check cannot see an overwrite of a segment's key, because the digest comes from the object it vouches for. [What this rests on](03-context-and-scope.md#what-this-rests-on) says what closes that.

#### Which other marketlake files the mirror holds

The grant and the mirror cover every file marketlake's `is_reader_file` names, including `quarantine.jsonl`, `actions/corporate_actions.jsonl` and `reference/`, refreshed for each decision. The snapshot records each ledger's SHA-256. The split records a snapshot read are recorded data, as rule 1 of [Data has a cost](../design.md#data-has-a-cost-except-the-data-that-cannot-be-recaptured) says. They are `src/ithildinruntime/data/splits.csv`, which ships in the release image, and the rows a [strategy bundle](../design.md#where-a-strategy-comes-from) adds. Each snapshot names the file's SHA-256, or where a bundle adds rows, the SHA-256 of the two files' SHA-256s, and the rows it read. No read touches marketlake's `actions/` ledger for a split, and every read of bars passes `adjust="none"`. A snapshot keeps each reader file's SHA-256 and none of its rows. A replay of a recorded decision reads the snapshot's own bars and quotes, and the partitions it read already show what the quarantine ledger admitted. A backtest over a sealed day is not such a replay, because it reads the partitions again under today's ledgers. The price is that marketlake keeps a replaced version of `quarantine.jsonl`, of the `actions/` ledger and of `manifest.jsonl` for 30 days only, as [its README](https://github.com/l3a0/marketlake#readme) publishes, so after that a recorded hash of any of them can no longer be checked against bytes. The manifest only grows by appending, so an old manifest hash can still be checked against the start of a later copy, except after a resync or an undo run by hand.

#### What stops a decision that reads the lake

**Table:** What the data worker can find in the lake, and what happens to the decision

| The data worker finds | What happens |
| --- | --- |
| A partition not yet in the bucket | It is "data not ready", which halts. For a quotes partition of the decision's day, the snapshot is stored first |
| No segment of an instrument, no row captured by the cut 15 seconds before the decision, or no capture every instrument has | The snapshot is stored and the decision halts, naming each prefix or partition and what it held |
| A quotes partition of the decision's day listed beside an instrument's that is not, or one with no row of the session's equity close, neither a data row nor a gap row tagged `spot_close` | The snapshot is stored and the decision halts, naming the partition |
| A partition that fails the check against the manifest's checksum | The decision halts. For a quotes partition of the decision's day, the snapshot is stored first |
| A bar partition that matches the manifest's checksum and cannot be read, such as one damaged before marketlake hashed it | The decision halts, naming the partition |
| A capture segment whose bytes do not hash to the SHA-256 the bucket stored, on a second download too | The snapshot is stored with what else was read, and the decision halts |
| An absent or unreadable file that `is_reader_file` names | The decision stops |
| A quarantined partition in the lookback | A test expects it to halt |

#### Who can read marketlake's bucket

Each environment's credential for marketlake's bucket reads and never writes, and each gets a row in design.md's `## Configuration` when
[#5](https://github.com/l3a0/ithildin-runtime/issues/5) first reads it. Each
environment has an AWS account of its own, so that credential is the
data worker's role in its environment's account, allowed by its own IAM
policy and by one read-only statement in marketlake's bucket policy that
names it, limited to the partitions, the segments, the manifest and the files `is_reader_file` names.

#### What the bucket policy's statement allows

The statement grants three actions.

1. `s3:GetObject`.
2. `s3:GetObjectVersion`, since the snapshot names each segment by its S3 version, and a second download of a segment asks for that version.
3. `s3:ListBucket`, limited by prefix to those keys, which include `<prefix>-live/journal/` and not the rest of `<prefix>-live/`. So every listing of the live segments names a folder under `journal/`, as the data worker's listing of one ticker's day does. The read of an unsealed day lists, so without it every decision inside a session halts on the 403. Without it S3 also answers a missing partition with "access denied" rather than "no such blob".

A [drill](../halts-and-drills.md#drills-with-no-alarm) checks
each of the three, and the data worker reads "no such blob" as "data not ready".
marketlake's bucket is encrypted with SSE-S3, so no KMS key is shared.

### Rule 9: a replacement VM's supervisor reads the run's plan

**A replacement VM's supervisor reads the run's plan, then runs.**
The supervisor instance holding the plan's lease writes the plan, the
same in every mode, and a VM that starts later reads it and runs the release it
names, as [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) says. Once a VM has read the plan, there is nothing to
restore, because every worker finds
its place by checking its own keys in S3. A runbook on [#11](https://github.com/l3a0/ithildin-runtime/issues/11) says when a person clears an
account's lease early with `ithildin lease clear`.

### Rule 10: the release is one container image

**The release is one container image, and each component runs in a
container of its own.** This is this doc's proposal. One Docker image holds the whole runtime: one Python
version, every dependency installed from `uv.lock` with its hashes
enforced, and an entry point per worker. Each component runs as its own
container from that image, and the supervisor as one more, so a
backtest, CI and the VM run the same bytes.

#### Who starts and restarts each container

The supervisor only sends messages, as [How a run starts](../design.md#rule-7-how-a-run-starts) says, so it
needs no power over containers. A systemd unit per container, under [Systemd
keeps every process running, up to a limit](#rule-7-systemd-keeps-every-process-running-up-to-a-limit), starts the supervisor before the session and each worker once the supervisor has finished its hold check and stored the run's plan, restarts it when it exits or
its heartbeat stops, and stops it after the run's end. No container holds the
Docker socket or the system D-Bus, because either one is root on the
host.

#### How a component could move off the VM

Eventually each component could
run on a machine of its own, or serverless. Results, heartbeats and the events that announce them all pass through S3, EventBridge and SQS, so moving a component changes only where its container runs. The queue is a port in `core`, with SQS as its adapter in shadow, paper and live and a named pipe fed by the memory-backed folder in a backtest and in CI, both held to one contract test suite.

#### What follows from one image and a container per component

Five things follow.

1. **The pin is an image digest.** It names the
   digest of the image built from a commit. The plan records the digest, and
   each worker halts with "release changed" if its own differs. A [rollback](#rule-6-a-rollback-is-a-pin-to-an-earlier-digest) moves the pin to an earlier digest, which takes the next session and which the
   VM keeps pulled.
2. **Each container is fenced off by itself.** Each runs as its own
   non-root user, given by its unit, with every capability dropped, a
   read-only root file system and no way to gain privileges, and none
   runs privileged or shares the host's network, process ids or IPC.

   Each mounts only its own worker's credential directory, read-only
   from memory-backed storage, which the host's provisioning step
   refreshes inside that directory before the credentials expire, so a
   mounted directory sees each new file. Only execution's credential
   reads the broker key, which is fetched into memory and never mounted.
   Execution also mounts each execution instance's folder of stop
   records, read-only, which holds no credential.
   Each container's error output reaches the journal under its own unit,
   and the stop handler keeps the end of it in a directory of the
   container's user, readable by that user alone.

   Each component's SQS queue refuses every send unless `aws:SourceArn` is one of that environment's own rule ARNs, so no person's role sends to any queue. A refusal written on `aws:PrincipalArn` instead would also refuse EventBridge, which delivers as a service.

   Each role's own policy admits no receive, delete or visibility change on another component's queue, and no purge, which `tests/test_shadow_bootstrap.py` holds. This doc proposes that each queue's own policy also refuse every receive, delete or visibility change but by that component's own role, and every purge, attribute change, delete or permission change but by the owner, because inside one account a role's own grant is enough. Nothing builds that refusal yet.

   An event only wakes a worker to check the keys it builds from the plan, as [A worker resumes by reading what exists](../design.md#rule-3-a-worker-resumes-by-reading-what-exists) says.
3. **The instance's credentials never reach a container.** The instance
   is launched with IMDSv2 required and a token hop limit of 1, set
   explicitly, because AWS's own
   [defaults](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-IMDS-new-instances.html)
   give 2 for an AMI that requires IMDSv2, and 2 lets a container
   through. A `DOCKER-USER` firewall rule also drops traffic from
   Docker's bridges to the metadata service's two addresses, `169.254.169.254`
   and `fd00:ec2::254`. It names those two and never `169.254.0.0/16`, because
   data, execution and monitoring ask AWS's time server at `169.254.169.123`,
   and a rule on the whole range would halt all three. [The drill on the metadata fence](../halts-and-drills.md#drills-with-no-alarm)
   tests this from inside each container.
4. **A restart writes its own record.** Each unit's stop handler on the
   host records why the container stopped, its count of restarts and
   the end of its error output, and the restarted worker, or monitoring
   if the worker does not come back, uploads that as its restart record.
   Stopping the Docker daemon stops every container, so a daemon restart
   is a failure of the run, which the host's `OnFailure` handler alarms
   on, and the daemon of a running VM is never upgraded in place.
5. **CI runs the same containers under their real unit files.** CI's required `units` check starts each worker's container and the supervisor's from its systemd unit, under the runner's own systemd and with the host's watchdog. So the restart path runs in what is tested, and the drills that crash, freeze or restart a worker run there as well as on the VM. A local backtest has no restart behaviour at all, so a crash fails it, and no second host that reimplements systemd gets written.

#### What CI runs on a pull request

CI builds the image on every pull request, in `ci.yml`'s `image` job, through the same reusable workflow, `.github/workflows/image.yml`, that publishing calls. That job checks the runtime image from inside it with no network, with `scripts/image_check.py`, whose docstring lists what it checks, and collects the `aws` suite in the test image. The ruleset requires both of its jobs, `image / wheels` and `image / image`, because the required `units` job needs them, and a required check that a failed `needs` skips reports as skipped, which GitHub counts as passing. The required `test` check runs the suite on the runner, on the same Python release the image holds. The `units` check loads the image that job saved and runs the units in it under the runner's systemd, as [How CI runs them](10-quality.md#how-ci-runs-them) describes, with `scripts/units_check.py`, whose docstring lists what it checks.

#### Why the guard on publishing is provenance

A branch of
this repository
can change a workflow, so no control on a pull request can promise that
it never publishes. The control is provenance.

#### Which jobs build and publish the image

`.github/workflows/publish.yml` runs only on a push to `main`, never on `pull_request_target`, `workflow_run` or a manual dispatch. Its jobs build the image once, so the runtime layers published are the ones the `aws` suite ran on, and the project's code in them is the commit's, which the image check compares file by file. A rebuild could not give the tested digest back, because `apt-get update` reads Ubuntu's archive as it stands that minute and each layer carries its build time.

1. **A wheels job builds the three packages PyPI has no wheel for.** They are the project itself and its two git dependencies, `marketlake` and `ithildincore`. `scripts/image_wheels.py` builds them and writes the hashed lists the image installs from. Building from source runs each package's build backend, which `scripts/image_build_constraints.txt` pins by hash, so a new release of it changes no wheel until a pull request moves that file. This job holds no `id-token` and no write scope, and its only output is that folder.
2. **An image job builds the image from those wheels.** It installs every package from a wheel, with `uv`'s `--no-build` and `--require-hashes`, so it runs no package's build code. It builds two targets, the runtime image and a test image that adds the dev group, on the exact Python release `.python-version` pins, checks the runtime image from inside it, checks that the test image's layers start with the runtime image's, and saves both as the run's artifacts for 7 days. It too holds no `id-token` and no write scope. Both jobs are `.github/workflows/image.yml`, which a pull request runs as well.
3. **A test job runs the `aws` suite in the test image**, against the test bucket and queues with the test role. It mounts the commit's checkout, because the suite reads which files git tracks, and puts the checkout's `src/` ahead of the installed wheel, because the suite reads the package's files from under the checkout. So the interpreter, the system libraries and every installed package are the image's, and the project's code is the commit's, which the wheel was built from. It moved here from `ci.yml`, and the test role's trust moved with it, rather than gaining a second copy, because two jobs purging the same queues would break each other.
4. **A checks job waits for the jobs of `ci.yml`'s own run for the push**, four of the checks the ruleset requires, `test`, `replication`, `slow-data` and `docs`, with `scripts/wait_for_checks.py`, and fails as soon as one does not pass. The latest attempt of each job counts, so a job that failed and then passed on a re-run lets the commit publish when the publish's own failed jobs are re-run. A workflow cannot wait on another workflow's jobs, and a commit on `main` can be one no check ran on until its push, so without this a commit whose suite failed would still publish an attested image. It reads `ci.yml`'s run rather than check runs by name, since any workflow that runs on the commit could name a job `test`. It reads workflow runs and nothing else.
5. **A publish job, which needs the test and checks jobs, pushes the runtime image's own bytes** to GitHub's container registry, tagged with its commit, and attests its build provenance. It runs in `.github/workflows/sign.yml`, a reusable workflow with no inputs, so each certificate names that file and no caller can steer what it signs. It builds nothing and runs no project code, so no test code or build code reaches its token, and the VM and the deploy job require that signer.

#### Which job holds which permission

**Table:** Which job holds each write permission

| Job | `packages: write` | `attestations: write` | `id-token: write` |
| --- | --- | --- | --- |
| The test job, `publish.yml`'s `aws` job | No | No | Yes, for the test role alone |
| The publish job, `sign.yml`'s `publish` job | Yes, and it alone | Yes, and it alone | Yes. The test role refuses it, because GitHub names a called workflow's own file in its token |
| The wheels and image jobs, `image.yml`'s | No | No | No |
| Each deploy, promotion, plan, apply, VM change and approved drill job | No | No | Yes, each in its own GitHub environment |
| Every other job | No | No | No. It reads only |

#### How a digest is checked before it becomes a pin

Before a digest becomes a pin, the deploy job, and the owner for live, runs `gh attestation verify` on it, requiring the signer `.github/workflows/sign.yml` on
`refs/heads/main`, and the deploy runbook on
[#11](https://github.com/l3a0/ithildin-runtime/issues/11) refuses a
digest that fails.

#### What else the build pins and keeps out

- Every action is pinned to a full commit hash.
- Every workflow job that runs uv runs the uv the `Dockerfile` builds with.
  `scripts/install_uv.sh` reads the `Dockerfile`'s uv line, pulls that image by
  its digest and copies `uv` out of it. It fails unless the image is built for
  the runner's own architecture and `uv --version` prints the line's version.
  So Dependabot's `docker` pull request for uv moves the image and every job
  together. astral-sh's setup-uv could not hold that pin. A release of it
  carries checksums only for the uv versions out when it was cut, so a newer uv
  needs a checksum written into each step by hand.
  `tests/test_image_workflows.py` fails when a job runs a uv command in a `run`
  step before the script, or uses an action named for uv. In a job that runs uv,
  it also fails on a step other than the install that writes `$GITHUB_PATH` in
  its own command, on a container and on a local action. It reads only the
  workflow text, so any other route to a second uv ahead of the script's, such
  as setup-python adding to `PATH`, rests on review.
- The image's base is Docker's official `ubuntu:26.04`, pulled from Amazon's
  public copy of those images, `public.ecr.aws/docker/library/ubuntu`, which
  asks for no login. The registry that CI's `units` job runs comes from there
  too, named in `scripts/units_check.py`. No `Dockerfile`, workflow or script
  pulls from Docker Hub, which refused GitHub's runners on 2026-12-16 and stopped
  every merge. `tests/test_docker_hub.py` fails when one does, and its docstring
  says which pulls it cannot see. The digest fixes the bytes, so the registry
  cannot change what is built. Amazon limits pulls with no login to
  [1 a second and 500 GB a month](https://docs.aws.amazon.com/AmazonECR/latest/public/public-service-quotas.html),
  and [counts them by address](https://aws.amazon.com/ecr/pricing/), so it
  refuses a runner whose address is past either limit. That runner then takes the
  same digest from Google's public copy of the same images, `mirror.gcr.io`,
  which asks for no login. `scripts/base_fallback.sh` does this for the build and
  `scripts/units_check.py` for its registry. Only a refusal for too many requests
  (HTTP status 429) from Amazon's registry does it. Every other error fails the
  job at once, and the second copy is tried once. A warning on the run says when
  it was used. The price is that the build rests on two outside services, and
  neither promises to serve it. Google
  [does not guarantee](https://docs.cloud.google.com/artifact-registry/docs/pull-cached-dockerhub-images)
  that its copy keeps an image, so a refusal can still fail the job. Running the
  failed job again starts it on a new runner, which Amazon may serve. For a
  `Publish` run,
  [When a Publish run fails](../what-a-person-runs.md#when-a-publish-run-fails)
  says how to tell that case from a fault in the build. A digest new on Docker
  Hub may also reach either copy late.
- That base and the uv image it installs with are each pinned by digest in the
  `Dockerfile`, and Dependabot's `docker` entry proposes each new digest. That
  entry ignores a new Ubuntu release, such as 26.10, because the base follows the
  VM's release. `.github/workflows/rescan.yml` rescans the image `main`'s head
  published with grype, every day, so a run GitHub drops is followed by another within a day, and
  fails on a hole rated high or critical that a fixed version exists for. It
  checks the image's attestation names `sign.yml` on `main` and scans by that
  digest, since a tag can be moved. It scans the whole image rather than the base
  alone, because the packages the image adds from Ubuntu's archive, systemd among
  them, and the interpreter uv installs sit outside both the base's digest and
  Dependabot. It scans `main`'s head, which the deploy pins on shadow. It holds
  no AWS role and does not read the pin, so after a rollback the digest that runs
  can differ from the one scanned. Like `lake-pin.yml`, a failed or missed rescan is a
  red run, or no run, that pages nobody.
- Each build upgrades the base's packages from Ubuntu's archive, so the next
  merge that publishes an image clears a rescan that names an Ubuntu package
  whose fix is published. The exception is a fix that needs a package added or
  removed, which `apt-get upgrade` keeps back and lists in the build's log. The
  build fails when any of the archive's package lists does not arrive. Waiting
  for the next base digest instead left the rescan red from 2026-12-10, and a
  red run that stays red hides the next hole. The price is that a package of the
  base can move in a merge whose diff does not name it. The build already took
  systemd and its libraries that way, the image check and the `aws` suite run on
  the bytes that ship, and what is published is never rebuilt on the way to
  another environment. A revert does not undo such a move, because its build
  takes the same package again, and so does every later merge. So the rollback is
  a pin to the earlier digest, and then a `Dockerfile` change that holds the
  package back, as
  [Roll shadow back](../what-a-person-runs.md#roll-shadow-back) says.
- The build deletes `/usr/bin/pebble`, a service manager written in Go that
  Canonical puts in the Ubuntu base. No package owns the file, so no upgrade
  reaches it, and a hole rated high or critical in the Go release it was built
  with turns the rescan red. Nothing in the image runs it. The image check fails when it is back
  on `PATH`. An exception for it in the rescan was rejected, because that
  would keep a program nothing uses and hide every later hole in it.
- The base is Ubuntu 26.04, the VM's own release, so the image's `journalctl` is
  the same systemd 259 that writes the host's journal. The image names
  `libzstd1` among its packages, because that `journalctl` loads zstd only when
  it reads a journal written in zstd. The Ubuntu 26.04 base holds it already, and
  naming it keeps it if a later base digest drops it. `.ubuntu-version` names
  that release once. The image check fails an image whose `/etc/os-release` or
  whose systemd major differs from it, a newer major included, and prints both.
  `tests/test_ubuntu_release.py` fails when the `runtime` stage's base, the
  runner of any job this repository's workflows define, or the text that names
  the release here, in the `Dockerfile` and in `image.yml` names another, so
  neither the base's digest update nor GitHub's move of `ubuntu-latest` can
  change the release unseen. The build board's workflow, called from another
  repository, picks its own runner, and reads no image and no journal. A move to
  another release starts with that file, and the VM's launch template in
  `infra/modules/vm/vm.tf` refuses an image of any other release. Its Python is the exact
  release `.python-version` pins, the release the runner jobs in `ci.yml` run the
  suite on. uv installs it and checks it against the SHA-256 its own release
  carries. The build is the one the Dockerfile's uv picks for arm64. The
  `test`, `replication` and `slow-data` jobs run on arm64 too, so they run that
  same build, from the checkout rather than inside the image. Three checks run inside the image: the `aws`
  suite, the image check and the `units` check. A patch release moves only by a
  pull request that changes that file, which a person opens when a rescan names
  CPython or a 3.12 security release is announced. It moves the `Dockerfile`'s uv
  too when that uv does not know the release yet.
- `.dockerignore` lets in `dist/image` alone, the wheels and lists the wheels job
  writes, so `.git`, `.venv`, every `.env` file and `.claude/` stay out. The
  Dockerfile copies nothing and mounts that folder only for the install, so no
  wheel lands in a layer, and no secret enters the build through an argument or
  an environment variable.
- marketlake's package is pinned to one commit by a direct URL in
  `pyproject.toml`, since it has no tags or releases, and `uv.lock` pins the
  rest. A plain install of it brings only the packages its reader needs, which
  are exchange-calendars, pyarrow and pyyaml. schwab-py and duckdb, which only
  its capture host needs, stay out of the image.
- pyarrow, the library that reads and writes marketlake's files, is pinned
  beside that commit to the version marketlake's `uv.lock` holds at it, which
  the capture host installs. A row read before the seal equals the sealed row
  only while the two match, so the two pins move in one pull request and
  Dependabot proposes no version update of pyarrow.
- Dependabot alerts and security updates are on, so a hole GitHub has reviewed
  in a package `uv.lock` pins from PyPI raises an alert, and Dependabot tries a
  pull request where a fixed version exists. GitHub raises
  [no alert](https://docs.github.com/en/code-security/concepts/supply-chain-security/about-dependabot-alerts)
  for an action pinned by commit hash. The price is a pull request the pins can
  refuse, which for pyarrow waits for marketlake.

#### What says the marketlake pin is due a raise

marketlake's contract, [How a consumer pins it](https://github.com/l3a0/marketlake/blob/6ee29a0e5a9c1315ce3febe85405f47ed1567935/README.md#how-a-consumer-pins-it),
has a consumer watch marketlake's `main`, because every commit the capture host
runs is on `main` first. `.github/workflows/lake-pin.yml` compares `main` with
the pin after each merge here, by hand, and on GitHub's schedule ahead of each
weekday's open. It reads marketlake's public repository with no credential. A
difference fails its run, which names what differs and what it asks for. The run
also fails where pyarrow here is not the pinned commit's, and where either side
could not be read.

**Table:** What differs from the pin, and what it asks for

| What differs | What it asks for |
| --- | --- |
| `SCHEMA_VERSION` is higher on marketlake's `main` | Raise the pin now, before the first session captured under that version, because the pinned reader refuses every row written under it |
| The bytes of `src/lake/segment_join.py` on `main`, or pyarrow's version in its `uv.lock` | Wait until marketlake's deploy of the change is known, then raise, because nothing says which commit the capture host runs |
| Both at once | Raise now, and take the rows read before a seal as possibly unequal to the sealed rows until the deploy |
| pyarrow here is not the version in the pinned commit's own `uv.lock` | Set it to that version now, or to the raised commit's where a rule says to raise now, because the two pins move together |
| `SCHEMA_VERSION` is lower on `main` | Raise nothing, because a newer pin reads the older rows where the lake's schema-version ledger holds their version |

The check is no pull request check, because marketlake moving must not turn an
unrelated pull request red. Nothing pages when no run starts, and GitHub drops
or delays most scheduled runs, so [#11](https://github.com/l3a0/ithildin-runtime/issues/11)
holds the check whose missing result alarms, before paper. The check has three
prices.

1. The price of a missed raise to a higher version is every decision inside a
   session until a release raises the pin, each halting with the reason.
2. The price of a missed raise of the join or of pyarrow is that rows read before
   a seal may differ from the sealed rows, with no halt.
3. The price of waiting for a deploy is a run that stays red until it is known, so
   a higher version that arrives meanwhile shows only in the run's text.

The run does not watch how marketlake writes a gap row tagged `spot_close`,
which the sealed read's close check relies on, as
[Which decisions read the sealed day](03-context-and-scope.md#which-decisions-read-the-sealed-day)
says. marketlake's README does not state that rule, so a check in the run would
test marketlake's internals, which no check here does. The run prints the step
below wherever it says to raise the pin or to wait for a deploy before raising
it, and checks none of it. The runtime relies on the rule all the same until
[l3a0/marketlake#1050](https://github.com/l3a0/marketlake/issues/1050) puts it
in marketlake's contract. The price is that the guard against a day sealed while
still open rests on how marketlake writes that row, as
[`### 2026-11-26` in design.md's decisions](../design.md#2026-11-26) records. At marketlake `6ee29a0`, the
pinned commit, two writers write such a row, and both write it at or
after the equity close.

1. The capture cycle of the equity close's own minute.
2. The close+5 guard, which runs five minutes after the option close.

Until [l3a0/marketlake#1050](https://github.com/l3a0/marketlake/issues/1050)
publishes the rule, the pull request that raises the pin re-reads, at the new
commit, which writers write such a row and when, checks that none writes it
before the equity close, and names the commit it read. This has two prices.

1. The re-read is a step a person can skip, and no check catches a skipped one.
2. A change to those writers that marketlake deploys before any raise goes
   unseen until the next raise.

#### How the image reaches each environment

The diagram under `### Four environments` draws the path from the owner's merge to each environment's pin.

The owner
makes the package public once after its first publish, so the VM pulls
by digest with no GitHub credential. The owner's merge deploys to shadow, the promotion job promotes shadow's release to paper, and deploying to live stays the owner's by hand, as `### Four environments` says.

#### What the containers cost

The price is a Docker daemon on the VM, running as root, to patch,
a unit per container to keep in step, an image build on every
pull request, and a verification step before each deploy. On Fargate the
same containers become tasks, each with its own role, and the queue
adapter stays SQS, as it already is on the VM.

### Rule 11: an environment scales out to a cluster of three VMs

**An environment scales out to a cluster of three VMs, and slice 1 runs one.** The containers spread across a cluster of three identical VMs in an EC2 Auto Scaling group, one in each of three availability zones. The cluster is the scale-out path, for a design load of 10 times slice 1's, while the MVP starts on a single VM, as design.md's `## Design for 10x, plan the rewrite before 100x, build at 1x` says.

#### How slice 1 runs on one VM

Slice 1 runs each environment's one VM in an Auto Scaling group of one, which replaces a lost VM without a person. That VM runs every instance of its deployment, two of each component, and one supervisor until [#210](https://github.com/l3a0/ithildin-runtime/issues/210) builds the plan's lease and two after it, under the units of [Systemd keeps every process running, up to a limit](#rule-7-systemd-keeps-every-process-running-up-to-a-limit), which give each supervisor instance and each worker instance a systemd unit of its own that restarts it, most of them up to a limit. Scaling out raises the group to three, one VM a zone, each running one supervisor instance and one instance of each component, so each component then runs three instances.

#### Which items hold for slice 1's one VM

The items below describe the cluster. These parts of them hold for the group of one as well:

- The first, second, fourth, sixth and seventh items.
- The third's test that a VM has gone once the group's record says it ended the VM. In a group of one, a claim from another VM is a claim of a VM the group replaced. Execution on the replacement trades mid-session, unless its restart switch is absent or cannot be read, as `runtime/restarts.py` says. It waits on the old VM's claim until the group has ended that VM, then takes the stage over, and later decisions send. Where every instance there came up halted, none takes over a stage with no stored result, and a page gives a person its step. A stage whose result is stored is looked at again only until the session's next decision comes due, though a restart of execution still takes it over.
- The third's self-fence, a VM stopping its own units when its supervisor instances find their own last heartbeat past the limit.

#### Item 1: how a lost VM is replaced

**The group replaces a lost VM.** A VM that fails EC2's status checks or stops is terminated and replaced from the group's launch template. That template holds the VM image and the provisioning step that, at boot, writes each worker user a credential file only that user can read, as [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store) says. The replacement starts in the same zone while that zone is up and in another when it is not.

The group replaces a VM in the hours it runs, and holds none outside them, as [The hours each VM runs](#the-hours-each-vm-runs) says.

So a replacement needs no person to start. Mid-session its execution trades, unless its restart switch is absent or cannot be read, and its supervisor pages that the machine changed and holds no strategy. A replacement like this one, for a failed status check, is no deploy, so it counts toward a limit of 1 a session, and a second one holds every strategy so a person looks at a fault that keeps recurring. A launch by an instance refresh counts toward no limit. Both are as [A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault) says.

#### Item 2: which release a VM that starts mid-session runs

**A VM joins the run its plan names.** A VM that starts mid-session runs the release the run's plan names, and the strategies it names, the image's or a bundle's. Its supervisor reads the plan as [Who changes a run](../design.md#rule-9-who-changes-a-run-the-plans-lease) says, and its path unit then starts its workers, which find their place by checking their keys in S3.

A VM that started on another release stops its units and starts them again on the plan's, and writes the reason "release differs from plan" to the restart record and to the host's direct alarm route.

The plan's release passes the same checks as a pin's, so one a rollback blocked during the session halts a replacement VM with "release pin not trusted" until the next session, while the VM already running keeps it until the stop. Whether a replacement should do otherwise is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s.

#### Item 3: when a VM counts as gone, and when a VM fences itself

**A VM has gone once the group's record says it ended it.** The proof is the group's scaling activity `Terminating EC2 instance: <its id>` reading `Successful`. Only then does an instance take over a send stage that VM's handler was running, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says. This holds for the group of one and for the cluster alike.

This doc proposes the rest of this item for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), as its row in [Proposals awaiting a ruling](09-decisions.md#proposals-awaiting-a-ruling) says.

**A VM also counts as gone when its supervisors go quiet.** Each supervisor instance's heartbeat blob names its VM. Another VM of the cluster counts a VM as gone once no supervisor instance on it has written a heartbeat within a limit longer than a supervisor's restart. This is for the cluster, where a VM may go quiet long before the group ends it, and it holds only beside the self-fence below.

A VM whose supervisor instances find their own last heartbeat older than that limit, as after a freeze, stops its units, which start again as a fresh member. So a woken VM never carries on work another VM took over. This self-fence writes the reason "own heartbeat stale past limit" to the restart record and to the host's direct alarm route.

Execution's check of the account's lease tag before every broker call stops a woken VM's send even if it tried.

#### Item 4: what each VM keeps to itself

**The VMs share no disk.** Each keeps its own watchdog, heartbeat files, local release file and lake mirror, so losing one costs its mirror's download and nothing else.

#### Item 5: what a zone's outage takes

**A zone's outage takes only its own VM.** Each VM sits in a subnet of its own zone, and nothing a VM needs to reach S3, SQS or the secret store lives in only one zone.

#### Item 6: how a new VM image rolls out

**A new VM image rolls out by instance refresh, at any time.** A change to the VM itself, such as an OS patch, a Docker upgrade or a new machine image in the launch template, rolls out through the group's instance refresh. The apply that makes the new launch template version starts it. On live that apply waits for the owner's approval, while on paper it follows the owner's merge at once. The rest of this item is this doc's proposal for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), apart from three rules that [design.md's decisions](../design.md#decisions) settle.

1. The apply job starts the refresh right after its apply, whatever the time, as [When a refresh may run](#when-a-refresh-may-run) says.
2. A session refuses to start where the latest refresh on its group was cancelled or its rollback failed, as [What a session checks before it starts](#what-a-session-checks-before-it-starts) says. Nothing builds this check yet.
3. The apply passes the new version to the refresh as its desired configuration, and never changes the group's launch template itself. The group names a specific numbered version, never `$Latest` or `$Default`, and no AMI alias from Parameter Store.

The figure below is a C4 dynamic diagram of one refresh that passes, from the job that applied the new template version to the group naming that version. It leaves out the owner's approval on live, when slice 1's group of one terminates its old VM, and a VM whose checks fail, which the subsections below give.

```mermaid
sequenceDiagram
    participant Job as The apply job that starts the refresh
    participant Group as The Auto Scaling group
    participant VM as Each new VM
    Job->>Group: starts the instance refresh, with the new version as its desired configuration
    loop One VM at a time
        Group->>VM: launches it and holds it out of service at the launch lifecycle hook
        VM->>VM: verifies the pin's provenance and pulls the image
        VM->>VM: waits for the read-only drill checks to pass, once #429 adds them
        VM->>Group: completes the hook
    end
    Group->>Group: names the new version once the refresh succeeds
```

##### When a refresh may run

A refresh may run at any time in every environment, during a session too. The new VM starts beside the old one, and takes over a send stage the old one left unfinished, as [Item 3](#item-3-when-a-vm-counts-as-gone-and-when-a-vm-fences-itself) says. Where one apply raises the capacity from 0 and makes a new launch template version, the refresh starts once the first VM is in service. Outside the VM's hours the group holds no VM, and the rollout starts one first, as [What an apply does outside the hours](#what-an-apply-does-outside-the-hours) says.

No other apply waits for a time of day either. Shadow's and paper's run as soon as they are merged or the owner runs them, and live's run as soon as the owner approves them. [Infrastructure code: when a change that can stop a cancel applies](../design.md#infrastructure-code-when-a-change-that-can-stop-a-cancel-applies) names the checks that stand between a bad one and a cancel.

##### What a session checks before it starts

A session refuses to start where the latest instance refresh on its group may have left two VM images on it. Nothing builds this check yet. [#11](https://github.com/l3a0/ithildin-runtime/issues/11) builds it, with the read of Auto Scaling's refresh status the runtime's role needs for it.

**Table:** What a session does with each answer about its group's instance refresh

| What AWS reports | What the session does |
| --- | --- |
| No instance refresh on the group | Passes this check |
| The latest refresh as `Successful` or `RollbackSuccessful` | Passes this check |
| A refresh still running: `Pending`, `InProgress`, `Baking`, `Cancelling` or `RollbackInProgress` | Passes this check, because a VM may be replaced at any time, during a session too |
| Any other status, such as `Failed`, `Cancelled`, `RollbackFailed` or an unknown one | Refuses, because a refresh that was cancelled or whose rollback failed can leave the group on two images |
| A status the session cannot read | Refuses |

A refusal gives the reason "session refused: last instance refresh did not end cleanly" where AWS reports one of those statuses, and "session refused: instance refresh status unread" where the session cannot read one. Each refusal alarms.

##### How two applies are kept from meeting

Every job that rolls out a new launch template version runs in one GitHub Actions concurrency group for its environment, which sets `cancel-in-progress: false`, so GitHub never cancels a job of the group once it has started. GitHub's page on concurrency, read on 2026-11-09, gives the group three properties ([Control the concurrency of workflows and jobs](https://docs.github.com/en/actions/writing-workflows/choosing-what-your-workflow-does/control-the-concurrency-of-workflows-and-jobs)).

1. One job of the group runs at a time, and "at most one job or workflow run can be `pending`".
2. A newly queued job cancels any older one still pending.
3. A group is shared across the repository's workflows.

A newer job replacing an older pending one loses nothing, because every apply runs what `main`'s head would apply: paper's VM job refuses a commit that is not `main`'s head, and test's, shadow's and paper's applies refuse one where `main`'s head has since changed the paths a push run watches. Each of these jobs, and the deploy and promotion jobs, reads `main`'s head before it assumes its role, so a re-run of an older run started after this check was added never holds the role, and the workflow lint in `tests/test_workflow_rules.py` fails a job that assumes such a role without that step first. The head checks also cover GitHub's warning that "ordering is not guaranteed". AWS also refuses a second refresh while one runs, as the list below says.

##### Why the group's template changes only when its refresh succeeds

The apply creates a numbered version of the launch template and passes it to the refresh as its desired configuration. It never changes the group's launch template itself, and the group names a specific numbered version, never `$Latest` or `$Default`, and no AMI alias from Parameter Store. AWS's pages, read on 2026-11-09, give four reasons this works.

1. The group's settings change to the desired configuration only "once the instance refresh succeeds" ([StartInstanceRefresh](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_StartInstanceRefresh.html)).
2. Automatic rollback "is only available if you specify a desired configuration", and restores "the configuration that you last saved on the Auto Scaling group before starting the instance refresh" ([Undo changes with a manual or auto rollback](https://docs.aws.amazon.com/autoscaling/ec2/userguide/instance-refresh-rollback.html)).
3. A rollback works only to "a specific numbered version", and is not available when the group uses `$Latest` or `$Default`, or a launch template that uses an AMI alias from Parameter Store ([Undo changes with a manual or auto rollback](https://docs.aws.amazon.com/autoscaling/ec2/userguide/instance-refresh-rollback.html)). A group that named `$Latest` would also take the new version the moment it was created.
4. A second refresh is refused with `InstanceRefreshInProgress` while one runs ([StartInstanceRefresh](https://docs.aws.amazon.com/autoscaling/ec2/APIReference/API_StartInstanceRefresh.html)).

So until a refresh succeeds, the group names the version its VMs ran before the refresh started, and a VM lost outside a refresh is replaced from that version, as [Item 1](#item-1-how-a-lost-vm-is-replaced) says. A job that dies before its refresh starts leaves the group as it was, and a refresh that has started runs to its end in AWS without the job.

After a rollback, the template's newest version holds the new image while the group still names the old one, so the next apply sees no change and starts no refresh. So the scheduled drift check compares the version the group names, and the version each VM runs, with the version the code makes, and reports any difference. On shadow, `check` in `infra/ci/vm_rollout.py` fails every shadow apply while the group names an older version than the template's newest. The drift check reads the same versions through the same function, `versions` in that file, and adds the comparison of each VM's version and of the template's newest with the code's.

##### What a refused apply does

No apply is refused for the time of day. On shadow and paper three other checks refuse one, and each fails the job, which GitHub emails the owner.

1. The plan removes or disables a queue, rule, target or queue policy.
2. The plan changes a protected store.
3. `main`'s head has moved on. Test's, shadow's and paper's applies refuse a commit whose files on the paths a push run watches differ from that head's, and paper's VM job refuses any commit but the head.

Live has no apply job yet. The Live step builds it with the same three checks, behind live's reviewer.

##### How many VMs a refresh replaces at a time

**Table:** How a refresh replaces the VMs of each size of group

| Group | The refresh's setting | What happens |
| --- | --- | --- |
| The cluster of three | Keeps at least 66 percent of the group healthy | The refresh replaces one of the three VMs at a time, so two stay up throughout |
| Slice 1's group of one | Sets a maximum healthy percentage of 200 | The group starts the new VM beside the old one, and terminates the old one only once the new one completes its hook |

Slice 1's group of one starts its new VM beside the old one. The job that applies the VM starts the refresh right after its apply, whatever the time, so a VM change merged during a session on shadow or paper, or approved during one on live, replaces the VM mid-session. Execution on the new VM trades, unless its restart switch is absent or cannot be read, its supervisor pages that the machine changed, and a decision whose send stage the old VM claimed and had not finished is taken over once the group has ended that VM, sending no new order, as [Which items hold for slice 1's one VM](#which-items-hold-for-slice-1s-one-vm) says. Two prices come with that. A decision that falls due while the old VM is ending and the new one is starting its run can be missed. And the stage taken over stores a halt for its decision, so that decision places no order the old VM had not already sent. On live the orders are real, so a leg the old VM sent alone can fill before the takeover cancels it.

##### How a new VM proves itself before it serves

A launch lifecycle hook holds each new VM out of service. The VM completes the hook only once four things have happened.

1. Its provisioning step has verified the pin's provenance. The pin names the release to run, as [The pin names the release](#rule-1-the-pin-names-the-release) says.
2. That step has pulled the image.
3. chrony reports the clock synchronised to AWS's time server, as [How the VM's clock is set](03-context-and-scope.md#how-the-vms-clock-is-set) says.
4. The read-only drill checks have passed.

The fourth joins the hook with [#429](https://github.com/l3a0/ithildin-runtime/issues/429), which runs the checks of the metadata fence and the routes to the broker key, written in `runtime/drill.py`, before the VM serves. Until then the hook waits on the first three, as `ithildin-hook.service` under [What the provisioning step writes, and in what order](#what-the-provisioning-step-writes-and-in-what-order) runs them.

The VM's role may complete the hook on its own group and nothing else in Auto Scaling.

##### What happens when a new VM's checks fail

A VM whose checks fail sets off four steps, in order.

1. The VM never completes the hook. Where the VM runs the release's layer and its hook refuses that layer, or cannot read the strategies' pin, the hook's own unit completes it with `ABANDON` and pages. Where its start-up data failed after fetching the provisioning script, the data's own traps, or its stop on an image without Docker or `gh`, complete it with `ABANDON` instead, as [Where the host's files come from](#where-the-hosts-files-come-from) says.
2. The abandon, or the hook's timeout, ends the VM.
3. The group launches another VM in its place. During a refresh with automatic rollback, AWS keeps trying the replacements for one hour before the refresh fails, as [its rollback page](https://docs.aws.amazon.com/autoscaling/ec2/userguide/instance-refresh-rollback.html) says. So a VM whose start-up fails after that fetch is replaced every few minutes through that hour, and a cause that clears within it, such as one of the start-up data's fetches of the host's files from GitHub failing and then answering again, lets a later VM pass.
4. A refresh that still fails rolls back to the earlier launch template version, which the group still names because the refresh did not succeed.

##### What rolls back a VM image that fails after its refresh

A VM image that passes its refresh and fails later rolls back by a revert commit on `main`, merged by the owner like any VM change, with live's reviewer approving it on live. That commit's apply starts a refresh whose desired configuration is the previous launch template version, at once on shadow and paper, and on live as soon as that approval is given, during a session too.

###### What a rollback on live must do

On live the apply job pulls the kill switch by itself before it replaces any VM, because an image known to be bad should place no new order. [#810](https://github.com/l3a0/ithildin-runtime/issues/810) builds it and holds each step. Five things must hold, and they hold too for a rollback applied any other way, such as from a laptop while GitHub is down.

1. **The pull comes first and rests on nobody's memory.** The job pulls the switch of every live account, keeps every entry that already stands in it, and journals each pull. It tells a rollback from any other VM change itself, and treats one it cannot tell as a rollback.
2. **The refresh waits for the cancels.** While a session is open, or the job cannot read whether one is, no refresh starts until, for every account, execution's entry saying the cancels are done answers that account's pull or a later one. An entry an earlier pull left never counts. With no session open nothing runs to cancel, so the job does not wait, and the next start's pass serves the pull. A session is open while its run's plan exists, its stop does not and the run's end has not passed by the margin [When a session counts as open](#when-a-session-counts-as-open) gives.
3. **No refresh starts beside a switch that does not stand.** A read just before the refresh shows every account's switch pulled, on every run, whether or not a session is open.
4. **A rollback that starts no refresh pages the owner from outside the VM**, because the bad image may have stopped monitoring too. The page names the account, the cause and the next step. Causes include a pull that was not stored or not journaled, cancels not done in time, a switch that does not stand, and a job that died.
5. **Only the owner skips the wait.** The bad image may be what keeps execution from cancelling. So once every account's switch stands pulled, the owner may cancel each open order at the broker's own console, and then approve a second run with the word that the console shows none. The word counts only where every switch has stood since before the owner read the console, because cancelling there stops no new order. That run need not wait for the cancels, keeps every other rule here, and records the word and who gave it. No agent session gives that word or approves that run.

An alarm fires when the refresh starts. The new VM's execution comes up under the pulled switch and sends no new order until the owner clears it. The price has three parts.

- The credential that replaces VMs can stop trading on every live account, and can write to the journal.
- A bad image that never finishes its cancels keeps running until the owner has cancelled at the console and approved again.
- The owner has to clear the switch after every rollback, one made between sessions included.

###### What a person does before a rollback on paper

On paper the apply follows the merge and pulls no switch. Where the bad image puts orders at paper's broker at risk, a person pulls the account's switch and sees that no order is open before merging the revert, as [Roll back a bad apply on paper](../what-a-person-runs.md#roll-back-a-bad-apply-on-paper) says. The pull comes first because the refresh stops both of execution's instances on the old VM, and the new VM's may not have started yet, so a pull made then can wait for that start before it cancels anything.

##### Why an app release never rolls out this way

An app release never rolls out this way, because two releases in one run write different bytes to one key, which the create-only rule turns into a halt. That rule lets each key be written only once, as [Processes and files](../design.md#processes-and-files) says. A release changes only at a session's start, through the pin and the promotion from shadow to paper to live.

#### Item 7: how Auto Scaling's events reach the owner

**Auto Scaling's own events reach the alert channel.** An EventBridge rule in each environment's account matches Auto Scaling's instance refresh failed, instance refresh cancelled, rollback started, rollback succeeded and rollback failed events, and its instance launch events, and sends each to the environment's push topic, as this doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11). These alarms start in AWS rather than on a VM, so they reach the owner while no VM is up.

#### The hours each VM runs

A VM costs the same idle as busy, and shadow's and paper's have work in about two fifths of a week. So each runs only in the hours below, from Monday to Friday, and its group holds no VM the rest of the time.

**Table:** The hours each VM runs, in New York time

| VM | Starts | Stops | What the hours hold |
| --- | --- | --- | --- |
| Shadow | 08:30 | 22:00 | The run from 09:00 to 17:30, and the evening step, whose last try starts at 21:40 and has sent its alarms by 21:55 |
| Paper | 08:30 | Once its night's work is done, by about 18:30, and no later than 08:00 the next morning | The run, whose stop is over and has sent its alarms by 17:47, and then the overnight replay, where one is owed |

`tests/test_vm_hours.py` holds these times to the units' own limits, so a longer step or an earlier stop fails a test. Live runs day and night until its own gate decides otherwise.

##### What starts and stops a VM

Each group carries two of Auto Scaling's own timers, `ithildin-<environment>-vm-start` and `ithildin-<environment>-vm-stop`. The start raises the group's size to 1 and the stop lowers it to 0. AWS runs both, so nothing on a VM or in GitHub has to be up for them. AWS says a timer can act up to two minutes late. Shadow's stop comes at 22:00, and paper's at 08:00, where it only bounds a night that has not ended by itself.

1. **A weekday morning brings a new VM**, unless one is already up, as after an evening's merge or where a person kept one. The start launches it from the group's template, as a replacement would. It boots before the run's 09:00 start, so its supervisor finds no plan for the day and the start pages nothing, holds no strategy and counts toward no limit on replacements.
2. **The stop runs at weekends too.** A VM that a person or an apply started outside the hours therefore ends by itself.
3. **The stop asks nothing on the VM.** It ends the VM whether or not work is under way, so the hours leave room for the longest the work may take. A person whose work runs past the stop, or into paper's evening, protects the VM first, as [Run a VM outside its hours](../what-a-person-runs.md#run-a-vm-outside-its-hours) says.

##### How paper's VM starts and ends at night

Most evenings paper's VM has nothing to do once the run is over. While a registered sample is open, each new release owes it [an overnight replay](06-runtime.md#a-new-release-over-an-open-sample-on-paper), which can take several hours, and a release can reach paper at any time of the night. So paper's VM stays up for a replay that is owed, and ends once it is done.

The figure below is a C4 dynamic diagram of one night on which a release arrives.

```mermaid
sequenceDiagram
    participant J as The promotion job
    participant B as Paper's bucket
    participant G as Paper's Auto Scaling group
    participant V as Paper's VM
    V->>G: sets the size to 0 once tonight's work is done
    G->>V: ends the VM
    J->>B: writes paper's pin with the new release
    J->>G: sets the size to 1
    G->>V: launches a new VM
    V->>B: reads the pin and runs any replay that is owed
    V->>G: sets the size to 0 once the replay is done
    G->>V: ends the VM
    G->>G: its own timer sets the size to 0 at 08:00 in any case
```

1. **The VM ends itself.** The replay's timer starts a try every 15 minutes from 18:00. A try that finds the night's work done under the release paper's pin names sets the group's size to 0, and the group ends the VM. On an evening with nothing owed, the 18:00 try finds that out and the 18:15 try ends the VM.
2. **It stays up while anything else is at work.** The try ends nothing while a service of the run, its start, its stop or the last send of alarm lines still works, or while the group replaces VMs, as after an evening's merge. The next try looks again. A VM that a person has protected stays up too.
3. **A new release starts the VM again.** The promotion job sets the group's size to 1 after it has written paper's pin. Where the VM is still up, this changes nothing. The VM reads the pin again after it sets the size to 0, and sets it back to 1 where the pin has moved or a call to AWS fails. So a release that arrives just as the VM ends itself still gets a VM. The job does this for every release, whether or not a replay is owed, because its log is public and a start made only for an open sample would show that one is open. Where nothing is owed, the VM finds that out and ends itself in about half an hour, which costs about 4 US cents. A VM started after 08:00 on a Saturday or a Sunday waits for the 18:00 try, for about 75 US cents. One started between 07:00 and 08:00 on those days gets no try, because the last one has started, and ends at 08:00.
4. **The stop at 08:00 is the upper limit.** The last try starts at 07:00 and is over by 07:50. So a replay that hangs, or that fails every try, keeps the VM up for one night and no longer. What is left stays owed, and goes on the next evening that paper's VM is up. After a Friday night that is Monday's, once paper has traded on the release, unless another release or [a person](../what-a-person-runs.md#start-a-vm-outside-its-hours) starts the VM at the weekend. A start of its own at the weekend was weighed and left out, because a replay is rarely left over the weekend. It takes a fault on a Friday night, or a release that arrives too late for its replay to end that morning.

Three permissions carry this, on paper alone. Each names paper's own group, where AWS lets a permission name one.

1. The promotion job's role may set the size of paper's VM group.
2. The VM's role may set that size too.
3. The VM's role may read the group's instance refreshes, which AWS grants for every group in the account or for none.

Two things can go wrong, and neither loses a replay.

1. **AWS refuses the promotion job's start.** The release stays on paper, the run on GitHub fails, and the replay waits for the next evening that paper's VM is up. The supervisor pages in the next session that no overnight replay has run on the release.
2. **AWS refuses the VM's own stop.** The try fails, so the host pages it, and the 08:00 timer ends the VM.

##### One setting holds the hours

`vm_hours` in `infra/shadow/vm.tf` and in `infra/paper/vm/vm.tf` holds each VM's start and stop. Set to `null`, it runs that VM all day and night. The group's configuration names a smallest and a largest size and no current one. So an apply leaves a stopped VM stopped, and the drift check reads neither state as a difference.

##### How a failed morning start reaches the owner

1. **A VM whose units started and then failed a check** pages from the VM within minutes of its boot, through the host's handler, which leaves most of the half hour before the run.
2. **A VM whose start-up data fails before its units start** pages nobody itself, because that data installs the host's handler. GitHub not giving it the host's files is one cause. The group gives that VM up, after an hour at most, and launches another, so a short fault mends itself.
3. **A VM that never comes**, such as where AWS has no machine to give, pages nobody either. The group goes on asking for one.

In the last two [the session-ready check](#what-the-session-ready-check-catches) pages at 09:30, when no report has come, which leaves half an hour before the first decision at 10:00. A page for each failed launch was weighed and left out, because the group retries a launch for as long as it fails, so one shortage at AWS would page again and again.

[When no VM came up in the morning](../what-a-person-runs.md#when-no-vm-came-up-in-the-morning) gives the steps.

[Drill a failed morning start on shadow](../what-a-person-runs.md#drill-a-failed-morning-start-on-shadow) tries the third.

##### What an apply does outside the hours

An apply that changes the VM's template raises the group's size to 1, waits up to 15 minutes for that VM, and then refreshes the group as at any other time. On paper it waits the whole 15 minutes at every hour and prints the same lines whether or not a VM was up, as long as that VM comes up in time. The job's log is public, and a VM that is up late at night would show that a replay is owed, so that a sample is open. A bad image or start-up file therefore fails and rolls back at the merge rather than at the next morning's start. The refresh runs even where that first VM did not come up, because the version it started on may be what the apply mends. The new VM runs until the next stop, or on paper until its night's work is done. An apply that leaves the template alone starts nothing.

A promotion moves paper's pin in storage and needs no VM. The next morning's VM reads it. A promotion still starts paper's VM, for the night's replay alone, as [How paper's VM starts and ends at night](#how-papers-vm-starts-and-ends-at-night) says.

##### What the hours cost

1. Each morning depends on AWS giving the group a machine, on GitHub giving the host's files, and on the fetch of the keys that check a release's attestation. While one of them fails, that environment misses decisions, and for a position held overnight nothing of the platform's sends a cancel, a loss stop or a kill switch's cancels.
2. Work at night or at a weekend starts with a command and a wait for a new VM.
3. Each hour a replay keeps paper's VM up at night costs about 7 US cents, so a whole night costs about 1 US dollar. Each new release costs about 4 cents where nothing is owed.
4. An evening's merge that changes a VM starts it, at the same 7 cents an hour. Shadow's then runs until 22:00 or, after that, until the next day's stop, and paper's ends itself.
5. The VM's journal ends with it. So a log shipper that is down at the stop loses the lines it had not shipped, and a page nobody could send is read in the log store, as [What stops the units after the run's end](#what-stops-the-units-after-the-runs-end) says.

#### How big each VM is

[#11](https://github.com/l3a0/ithildin-runtime/issues/11) measures slice 1's use and sizes the machine so measured use stays at or under half its memory, as [Design ahead](../design.md#design-ahead-and-write-down-where-the-build-stops) asks.

**Table:** The machine each VM runs on, in slice 1 and in the cluster

| VM | Containers it runs | Machine | Price |
| --- | --- | --- | --- |
| Slice 1's one VM | 16, about 1.6 GB at an estimated 100 MB each, and about 1.9 GiB measured on shadow | `t4g.large`, 8 GiB, in unlimited CPU credit mode, with a 20 GB gp3 root volume, on shadow | 0.0672 US dollars an hour on demand in us-east-1, by the AWS Pricing API read on 2026-12-03. With the root volume, at 0.08 US dollars per GB a month, and the public address, at 0.005 US dollars an hour, about 54.31 US dollars a month day and night. In the hours above, where the disk is paid for only while a VM is up, about 22 a month for shadow and about 16 for paper, so about 38 for the two in place of about 109. A night a replay keeps paper's VM up adds at most about 1. CPU above the 30 percent baseline adds 0.04 US dollars per vCPU-hour. A `t4g.medium` with 4 GiB held 78% of its memory in use with every container idle, past the half that the sizing rule above allows, so shadow's VM is a `t4g.large`. Paper's machine is chosen in [#397](https://github.com/l3a0/ithildin-runtime/issues/397). [#11](https://github.com/l3a0/ithildin-runtime/issues/11) measures the first VM's memory and disk |
| Each of the cluster's three VMs | 8 | A 2 GB machine such as `t4g.small` | Roughly 2 cents an hour |

Both machines the table names are burstable: each earns CPU credits and spends them to run above a baseline, which [AWS's baseline table](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-credits-baseline-concepts.html) puts at 30% of each vCPU for `t4g.large` and 20% for `t4g.small`. So the measure of load counts CPU beside memory, shadow shows whether the named machine holds, and the machine stays as named.

Monitoring judges CPU against one baseline in every environment, `CPU_BASELINE` in `src/ithildinruntime/monitoring/load.py`, which is the `t4g.large`'s 30%. A test fails when any machine type named under `infra/` has another baseline, so a VM on such a machine, such as the cluster's `t4g.small` at 20%, first needs the baseline to become a setting for each environment.

#### What one VM risks until the cluster

Until load calls for the cluster, losing the VM or its zone stops the environment until the group starts a replacement. The replacement pages that the machine changed and trades on, with the same exception as [Item 1](#item-1-how-a-lost-vm-is-replaced), and a second such replacement in the session holds every strategy. A send stage the old VM left unfinished is taken over once the group has ended that VM, and later decisions send, as [Who takes over a dead send stage](../design.md#rule-9-fifth-item-who-takes-over-a-dead-send-stage) says with its exception. A decision that falls due while no VM runs is missed. The morning's start carries the same risk, as [What the hours cost](#what-the-hours-cost) says.

#### What scaling out costs, and what comes past it

Scaling out costs three VMs per environment, each on the machine the table names for the cluster, and subnets in three zones. It brings [five drills](../halts-and-drills.md#drills-with-no-alarm), which run before anything relies on the cluster. Each VM group has a written limit of deployments, and the next split past it is an account-to-group mapping in configuration, as design.md's `## Design for 10x, plan the rewrite before 100x, build at 1x` says.

### Four environments

Test, shadow, paper and live run in separate environments.

1. GitHub's CI is the test environment.
2. A merge to `main` deploys to shadow.
3. The promotion job then deploys the release to paper, outside paper's session hours. It waits for no shadow session on the release.
4. The last step, to live, is the owner's own, by hand, which hard limit 1 requires, since under it no agent places a live order or moves money.

Hard limit 6, in CLAUDE.md and in the charter, matches: merging to `main` is the owner's, a merge deploys to shadow and then to paper, and deploying to live is the owner's, by hand.

What this section says an agent cannot reach, it says of the design. Until agents move off the owner's admin login, a move deferred on [#32](https://github.com/l3a0/ithildin-runtime/issues/32), those statements are rules agents follow, as [A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault) says. `main`'s ruleset refuses a push straight to `main`, so a change to `promote.yml`, the workflow the promotion role trusts, comes through a pull request. The admin login can change the repository's settings and undo that, so against it this too is a rule agents follow.

The owner's and the operator's credentials still span environments by design. One read-only grant lets the promotion job judge shadow. [Each environment has an AWS account of its own](#environment-rule-11-each-environment-has-an-aws-account-of-its-own) says which AWS account each environment lives in.

#### Why each mode gets an environment of its own

Modes kept apart inside one VM and one bucket, by key prefix and by the account a lease names, would let one wrong role or one wrong prefix reach every mode: a drill could pull the live switch, or a shadow run could read a broker key. With an environment each, no runtime role of one environment can reach another environment's resources.

#### What this doc proposes beyond design.md

What `### Four environments` adds to the environments, accounts and pipeline that design.md's `## Decisions` settles is this doc's proposal for [#11](https://github.com/l3a0/ithildin-runtime/issues/11):

- the records a promotion reads
- a pin's form and checks
- each role's reach
- the trust rules
- the drills.

#### What an environment holds

An environment is a set of resources:

- a machine
- a bucket
- roles
- a broker credential
- a heartbeat check
- a release pin
- the EventBridge rules, SQS queues and dead-letter queues that carry its events.

Shadow, paper and live each run exactly one mode, the one with the same name. Test is GitHub's CI, which runs backtest mode among its checks, and backtest mode also runs on a developer's machine, outside every environment.

**Table:** What each of the four environments runs on

| Environment | Runs | Machine | Bucket | Broker credential | Release pin |
| --- | --- | --- | --- | --- | --- |
| Test | CI's checks on every pull request and every push to `main`, as [How CI runs them](10-quality.md#how-ci-runs-them) says | A GitHub runner, gone after each run | The test bucket and test queues, which only the store and queue suites' runs on `main` touch. Backtests keep the memory-backed folder | None | None. CI tests the commit it builds |
| Shadow | Shadow mode on live data | The shadow VM, scaling out to a cluster | The shadow bucket, with the shadow journal | None. Shadow fills in the simulator | Moved by the deploy job once the owner merges to `main` |
| Paper | Paper mode | The paper VM, scaling out to a cluster | The paper bucket, with the paper journal | Alpaca's paper key, readable by paper's execution user alone | Moved by the promotion job to the digest shadow's pin names |
| Live | Live mode, once the owner switches | The live VM, scaling out to a cluster | The live bucket, with the live journal | A live key at Alpaca, for the platform's own account, which nobody trades by hand. [What stops the live key from withdrawing money](#what-stops-the-live-key-from-withdrawing-money) says how hard limit 5 holds for it | Moved only by the owner, by hand |

Shadow, paper and live each have their own VM, bucket and roles, and shadow's simulated account never shares a machine with paper's broker key. The drills that try one environment's roles against another's run between every pair.

#### What stops the live key from withdrawing money

Alpaca's trading API offers whitelist endpoints and no published withdrawal route. So crypto is never enabled on the platform's account and no withdrawal address is whitelisted, proven by a read-only check of `GET /v2/account` and `GET /v2/wallets/whitelists` before the live gate and at each session's start and end after.

A whitelist entry the key adds between sessions turns approved on its own after 24 hours, so Alpaca's email to the owner warns of it and withdrawing needs the owner's web login, since [Alpaca removed the API route](https://docs.alpaca.markets/us/changelog/2026-07-10-crypto-withdrawal-fe07e7d).

That, with the rule that moving money out requires a human's sign-off, is how hard limit 5 holds, as [#10](https://github.com/l3a0/ithildin-runtime/issues/10) records. That limit says a broker credential never carries withdrawal or transfer permission.

#### What the runtime's VM and bucket mean on every architecture page

Where any architecture page says the runtime's VM or the runtime's bucket, it means the one in the environment at hand. The VM means that environment's one VM in slice 1, or each of its three VMs once it scales out to the cluster in [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms).

#### How a digest moves from a merge to paper

The figure below is a C4 dynamic diagram.

```mermaid
flowchart TB
    merge["The owner's merge to main"] --> publish["Publishing workflow<br/>builds the image once, tests it,<br/>then pushes and attests its runtime image"]
    publish --> deploy["Deploy job<br/>writes the deploy record and shadow's pin"]
    deploy --> shadow["Shadow runs the digest<br/>from its next session"]
    deploy --> promote{"The promotion job runs each night, or when the owner starts it.<br/>Is the digest free of a block, a pause<br/>and a comparison on shadow that differs?"}
    shadow -. "a comparison that differs holds the digest" .-> promote
    promote -- "Yes" --> paper["Write paper's pin and promotion record"]
    promote -- "No" --> refuse["No promotion"]
    paper --> live["Only the owner moves live's pin, by hand"]
    rollback["ithildin pin set<br/>writes a block record for the digest it replaces,<br/>then an earlier digest as the pin"] -. "the block record it reads" .-> promote
    pause["The owner runs ithildin promotion pause,<br/>before a rollback moves paper's pin"] -. "holds back every digest while it stands" .-> promote
```

The diagram shows a digest's path from a merge to paper, which is the same with a registered sample open on paper or not. Look for the rollback's block record, which stops a promotion from putting the rolled-back digest back. It does not stop a newer digest from a later merge, which the owner's pause does, as the rule on pins below says. Nothing that stops paper, such as a halt or a set kill switch, stops a promotion.

#### The rules that keep the environments apart

Eleven environment rules keep the environments apart. Environment rules 1 to 8 follow as a list, and environment rules 9, 10 and 11 follow it under headings of their own. They are numbered apart from this page's Rule 1 to Rule 11, so environment rule 9 and Rule 9 above are different rules.

1. **A merge deploys to shadow, and the promotion job promotes shadow's release to paper.** The promotion waits for no shadow session, with a registered sample open on paper or not, so paper takes shadow's newest deploy at the next night's run. A comparison on shadow that differs still holds its digest, by environment rule 2. The price is that a fault CI misses can halt a paper session, during a sample too, and paper trades no money. CI runs the tests on every pull request, with no AWS credential.

   When the owner merges a pull request to `main`, the publishing workflow of [The release is one container image](#rule-10-the-release-is-one-container-image) builds the image, runs the store and queue suites in it against the test bucket and queues, waits for the commit's own `ci.yml` checks to pass, publishes the runtime image the suite's image was built on and attests its provenance, as [Which jobs build and publish the image](#which-jobs-build-and-publish-the-image) says.

   A deploy job, `publish.yml`'s `deploy`, then takes these steps through `scripts/deploy_shadow.py`.

   1. It confirms through GitHub's API that its commit is the merge commit of a pull request merged into `main`.
   2. It compares its commit with `main`'s head at run time and refuses otherwise, so a re-run of an older commit refuses too.
   3. Where the commit changes a file that starts `infra.yml`'s apply, it waits for that push's `tofu apply (shadow)` job to pass and refuses if it does not, so a merge that adds a route deploys only once the route exists. The job takes steps 1 to 3 before it takes the deploy role's credentials, because the wait can outlast the role's one-hour session, and the full run that follows finds the apply already passed. Between the wait and the role, a step of the job's own reads `main`'s head from GitHub and refuses a commit that is not it, so a re-run of an older run never holds the deploy role.
   4. It refuses a blocked digest, and a block record it cannot read.
   5. It verifies the attestation, requiring `sign.yml` on `refs/heads/main` and the commit itself as the source.
   6. It compares its commit with `main`'s head again, because a merge can land while the full run reads the block record and verifies the attestation, after its step 2. Its wait for the apply, which can queue behind an earlier apply, ran before the credentials and is bounded by the deploy job's limit of 170 minutes.
   7. It refuses a blocked digest again, because a rollback's block can land while it runs.
   8. It creates a deploy record for the digest, which only the deploy role can write and nobody can overwrite. A re-run of the same commit finds its own record, reads it back, and goes on where it names the same digest. So a record names a digest that passed every check before its pin write, which can still fail after it.
   9. It writes the digest as shadow's pin.

   Deploy jobs run one at a time, in one concurrency group that cancels none halfway, so a run that passed its first head check before a newer merge cannot write its older pin over the newer one. The job prints only a pass for each step that passed, one line for a step that failed, naming the step, what it requires and why it failed, and a count. A deploy that fails leaves shadow on its earlier pin, so the next session runs the earlier digest, unless its pin write itself failed, after which the pin may name either digest. Nothing pages that, and the failed `Publish` run on `main` is how the owner learns of it, through GitHub's email to the person who merged, where their notification settings send one. [#654](https://github.com/l3a0/ithildin-runtime/issues/654)'s alarm on a deployment state that cannot be read covers only a deploy that could not read its block record, and no alarm yet pages shadow's pin falling behind `main`'s newest attested digest, which [#347](https://github.com/l3a0/ithildin-runtime/issues/347) holds.

   A promotion job, `promote.yml`'s `promote`, runs on a schedule each night, or when the owner dispatches it from `main`, with no input naming a digest, in a GitHub environment of its own, `paper-promotion`. A dispatch runs the same steps on the same digest a slot would, so it changes when a promotion runs and never what it promotes. It lets the owner try a fix to the promotion, or give paper a release it waits for, without waiting for the night. Agents run on the owner's login, so only an instruction keeps a session from dispatching it: [Run the promotion job now](../what-a-person-runs.md#run-the-promotion-job-now) says the owner dispatches it and no agent session does. The environment names no required reviewer, because each slot below would wait for an approval, and the only reviewer available is the login agents also run on. GitHub drops or delays scheduled runs, and [l3a0/quantitative-trading#587](https://github.com/l3a0/quantitative-trading/issues/587) measured about 11% of slots firing. So the job has a slot every 15 minutes from 23:00 to 12:45 UTC, 56 a night, which leaves a night with no run at about 0.15%. 23:00 UTC follows the session's stop and 12:45 UTC precedes the next session's timer under either clock. Before any step, two checks stop a run with nothing reported.
   - A run that starts inside paper's session hours, from the host's session timer at 09:00 to its stop timer at 17:30 New York time on a weekday, stops. A dispatch fails there, so the owner sees why. A scheduled run there, which GitHub delayed or a person re-ran, ends with a notice and passes. GitHub does start slots late: two scheduled runs started near 10:58 New York time, [run 47539172907](https://github.com/l3a0/ithildin-runtime/actions/runs/47539172907) and [run 47670144166](https://github.com/l3a0/ithildin-runtime/actions/runs/47670144166), both on a weekend, when the check lets them run. Neither ending reports, so the silence alarm, which pages after 38 hours with no report, can page after a night whose every slot started late.
   - A run whose commit is not `main`'s head stops, so a re-run after a merge never judges with older code. The job reads the head before it takes the promotion role, and the script reads it again once it holds the role.

   Steps 9 and 10 read the clock again just before they write, and a run that reaches either inside session hours waits and pages nothing. So no run starts a write of paper's record or pin inside session hours, however long its reads took.

   Then it takes these steps through `scripts/promote_paper.py`.

   1. It takes the digest shadow's pin names, which is the newest digest shadow deployed, since the deploy job writes the pin after the digest's deploy record. A pin that is missing or names no digest refuses under `check-failed`. It judges that one digest, so a night the schedule drops never lets a later run promote an older digest over a newer one paper already runs.
   2. It ends, writing nothing, where paper's pin already names the digest and paper holds its promotion record, because a promotion fires once per digest. It also ends where the pin names a digest shadow deployed after this one, by the times in shadow's deploy records, so a shadow rolled back by hand never takes paper back with it. It goes on where paper has no pin, or the pin names a digest shadow deployed before this one, which a new promotion and a pin write that failed after its record both leave. It also goes on, and writes the record, where the pin names the digest and paper holds no promotion record, which only a pin written by hand leaves. It refuses where paper's promotion record of this digest names another digest, where the pin names no digest, and where the pin names another digest and shadow's deploy record of either one is missing, names another digest or names no time. A pin naming a digest shadow deployed at the same instant as this one is kept.
   3. It ends the run, writing nothing and paging nothing, where a comparison shadow stored on the digest differs, by environment rule 2. It waits for no session.
   4. It requires shadow's deploy record for the digest, which names its commit.
   5. It verifies the attestation, requiring `sign.yml` on `refs/heads/main` and that commit as the source.
   6. Where the commit changes a file that starts `infra.yml`'s apply, it requires that the push's `tofu apply (paper)` job passed. It reads the job once and never waits, because it runs hours after the merge, so an apply still running ends the run as not yet ready. Without the apply, paper's session-start check refuses a release whose routes need a rule paper lacks.
   7. It requires that paper's VM runs the host files the digest's commit holds, on every digest, whether or not its commit started an `infra.yml` run. A paper VM job passes only once its rollout finds the group on the template's newest version, and only on `main`'s head, so the newest attempt of `tofu apply (paper VM)` that passed, in `infra.yml`'s push and dispatch runs on `main`, names the commit paper's VM was built from. The job reads those runs newest first, a page at a time, with every attempt of each run's jobs, and stops at that attempt. It refuses where that attempt's commit is not on `main`'s history, because a run from a tag named `main` names `main` as its branch, and a tag can carry an `infra.yml` edited to run the job off `main`. It then compares the host files the VM fetches, `host/ithildin_host.py`, `host/ithildin_provision.py` and `host/paper/`, and `.ubuntu-version`, which the VM's image and every release's base image follow, at that commit and at the digest's commit, with `git`. So `promote.yml` checks out the whole history.
       1. Where they match, the step passes. A paper VM change that is not one of those files, such as `infra.yml` alone, changes how the VM is built and not what a release meets, so it never holds a promotion back.
       2. Where paper's VM was built from a later commit than the digest's, the run waits and pages nothing, because shadow runs that later digest at its next session and it promotes. Nothing pages a shadow pin that never moves past the digest, which [#347](https://github.com/l3a0/ithildin-runtime/issues/347) holds.
       3. Where paper's VM is behind the digest's commit, the run waits while a newer paper VM attempt is still running. Otherwise it refuses and pages under `check-failed`, naming the commit the VM was built from and the newest attempt since that waits on a protection rule of `paper-vm` or failed before its `Apply` step.
       4. A newer attempt that failed after its `Apply` step started refuses, even where the files match, because the host files paper's VM runs are then unknown. An attempt that failed before `Apply`, such as one refused as not `main`'s head, changed nothing and is passed over.
       5. Where no paper VM job has passed, or a run from before the job comes first, it refuses. A `git` read that fails, and an answer from GitHub the step cannot read, such as a job with no attempt number, a finished run that lists no jobs, or one that lists `paper VM inputs` with no paper VM job, refuse under `read-failed`. A run cancelled before its jobs started, or one GitHub could not start, lists no jobs, and the step refuses at it on every run until a newer paper VM job passes, because an answer that lost a run's jobs looks the same.
   8. It refuses a digest blocked in shadow's bucket or paper's, every digest while a pause on promotion stands, and a block or pause read that fails. This is its last read before it writes, because a rollback or a pause can land while it runs.
   9. It creates the promotion record, only where none exists.
       1. The record names the digest, its commit, the run and the time.
       2. Its `replay_owed` member names each sample the release owes a replay, and is empty while none is open. The step finds them through `runtime.sample.open_samples`, which reads the samples' records on paper's account, as [The two records of a sample](08-crosscutting-concepts.md#the-two-records-of-a-sample) says.
       3. A sample's record that cannot be read counts as an open sample. It holds no release back, because the sample's verdict waits on the replay recorded here, and no order depends on the read. The run gives paper the release, says that a record in paper's bucket could not be read, and then fails and reports `read-failed`, which pages. Its log is public, so it names no sample, and the promotion record names the replay the release may owe. The price is that only the run that takes the release pages, since a later run finds paper already on it. A sample that had in fact ended may also be recorded as owed a replay it does not need. Where the samples could not be listed, the record names no sample, and the release owes a replay to every sample that was open when paper took it.
       4. A re-run finds its own record, reads it back, and goes on where it names the same digest and each replay this run owes.
       5. A record that leaves one of those replays out cannot be rewritten, such as one from before the sample opened, so the step refuses under `check-failed`. [`ithildin pin set`](../what-a-person-runs.md#ithildin-pin-set---environment-e---digest-d---reason-why) then gives paper the digest and records the replay. A sample's record that cannot be read can bring the same refusal on a re-run, where the run's own earlier record does not name that sample.
       6. A record does not show that paper's pin moved, because step 10 can fail after it. A later run may then take a newer digest, and the earlier record still names a replay owed for a release paper never ran. So [the overnight replay](06-runtime.md#what-is-owed-and-what-settles-it) reads what is owed from the pin and from the plans paper's sessions stored, and never from these records.
       7. A record written before [PR #924](https://github.com/l3a0/ithildin-runtime/pull/924) also holds what the job counted while it waited for shadow. Nothing reads those members, so the record keeps format 1.
   10. It writes the digest as paper's pin.

   The job then starts paper's VM for the night's replay, as [How paper's VM starts and ends at night](#how-papers-vm-starts-and-ends-at-night) says. A start AWS refuses fails the run and takes nothing back, since paper has the release by then.

   Runs take turns in one concurrency group that cancels none halfway. The job prints only a pass for each step that passed, and one line naming the step that refused or waits, why, and the reason a refusal pages under. Each run that reaches its steps reports to the promotion check, as environment rule 2 says. So a digest reaches paper only through an owner's merge.

   Live's pin moves only by the owner's hand, which is hard limit 1, and the board sits before the first switch to live. The owner pins live only a digest that has run on paper.

   **What a release owes an open sample.** Paper keeps taking releases while a sample is open, so a fix to the gate or to a halt reaches it like any other merge, and so does the release that carries an end the owner declared early. Three rules follow.

   - Each release owes the open sample a replay of the sample's sessions. The promotion's record names the sample, and the sample's verdict waits for each replay owed. The replay runs overnight on paper's VM once paper has taken the release, and it holds no promotion and no session. [A new release over an open sample, on paper](06-runtime.md#a-new-release-over-an-open-sample-on-paper) says how it runs. One release whose replay gives the recorded orders of every session settles each replay owed before it.
   - A replay that shows a different order pages the owner. Once paper has traded on that release, the difference closes the sample, as a change to the decision path does. Paper has traded on it once the sample has run a decision on it, whether or not that decision sent an order. Where the owner rolls paper back before then, the sample goes on. A session already under way keeps its release, so a rollback in the middle of one comes too late for that session's later decisions.
   - A rollback goes by `ithildin pin set` as at any other time, and its change record names the replay it owes in the same way. A sample's record that cannot be read never holds a rollback back.

   A fault CI misses can reach paper during a sample. The kill switch and the strategy's off switch stop paper's trading at once, whichever release runs.

   The price is that a long sample can owe a replay for most nights, and that paper can trade on a release that changes the strategy's orders before its replay has finished, which ends the sample. A replay also reads only the sessions that came before the release, so it cannot find an order the release changes on a later session's inputs alone.

2. **A comparison on shadow that differs holds its digest from paper.** The promotion job waits for no shadow session, and it reads every run of shadow's on the digest since the digest's deploy record, however long ago. So a difference holds the digest for as long as shadow keeps it, until the owner's next merge builds a new one, with a registered sample open on paper or not.

   What holds the digest depends on whether the run on it finished, meaning it stored its stop.

   - **A finished run** holds the digest where a decision in its plan has no comparison that matched. The decision differs or was not compared, or its comparison names another release, cannot be read, halted or was never stored. A decision the comparison lists twice must match both times.
   - **A run with no stop**, because it is still running, halted, or ended with no record when its machine was lost, holds the digest only where it stored a comparison that does not match. Its halt or its silence pages on its own.
   - **A run whose plan holds no decision**, such as a weekday market holiday's, holds nothing.

   A digest held this way ends the job's run with nothing written and pages nothing, because the comparison pages by itself. Two states refuse and page instead.

   - A session whose plan and stop name different releases, or whose comparison names a decision its plan does not, refuses under `check-failed`, because the runtime writes neither.
   - A run that stored a stop or a decision and no plan refuses under `read-failed`, because the supervisor writes the stop from the plan.

   A dead-man check that missed a ping, a session that halted, and a session a drill halted hold nothing by themselves. A session that a drill halted is compared like any other, so a difference in it that nothing explains holds its digest.

   The replay reads each decision's own recorded inputs, matched by checksum, and never marketlake's sealed day, so a difference most often means a difference in code. A clock fault or a late send on shadow, which the replay on the decision's own time cannot meet, also reads as one, and so does a send halt shadow stored before its broker answered anything, such as a takeover of a gone runner's claim, a breaker's refusal or a failed read of the broker. A difference a journaled record of shadow's can cause and explains, such as a hold or a switch pull where shadow stopped, counts as a match, as [What the comparison reads](06-runtime.md#what-the-comparison-reads) says. A drill's own record, the file that `ithildin drill record` writes to the account's bucket outside the journal, explains no difference. A difference nothing explains blocks that digest's promotion, pages the owner once per session, and switches no strategy off. Paper may already run the digest when the page comes, and a person rolls paper back by its pin, as environment rule 4 says, or, where no other digest at or above the floor is one a rollback may write on paper, stops it with the switches and the broker's console, as the fifth rule of [What shipping the host's files in the image must hold](#what-shipping-the-hosts-files-in-the-image-must-hold) says and [the floor's stop steps on #691](https://github.com/l3a0/ithildin-runtime/issues/691#issuecomment-7683334975) hold until the runbook does. A comparison that cannot read an input never reads as a match.

   Monitoring's stage `monitoring/replay` records the comparison, in a row after the send stage, once per session at its last decision, as [The comparison with a replay of the same day](06-runtime.md#the-comparison-with-a-replay-of-the-same-day) says. Its result names the release digest the run's plan names, and the promotion job finds it through the run's `plan.json`. A decision where the send stage and one of its inputs halted plans no order on either side, so it matches with no replay. Every other decision's stages run again in a folder of monitoring's own, on what shadow recorded, with a broker that answers from shadow's stored reads and sends nothing, as [How a decision is replayed](06-runtime.md#how-a-decision-is-replayed) says.

   The promotion fires once per digest, and writes a promotion record beside paper's pin.

   The job reads nothing that stops paper, because a stop and a release are independent. An open halt, a hold, a fired loss stop, a set switch and a strategy's off switch each stand in the account's own records, which every release reads. So a release that arrives while a stop stands sends none of the orders that stop holds back, until a person clears the stop. A strategy's halt or off switch holds back that strategy's orders, and the others the whole account's. A fix can therefore reach a stopped account. A lease a lost VM left and an override not yet applied stop no order under any release, so neither holds one back. `tests/test_promote_while_stopped.py` holds each case, and `tests/test_order_inputs.py` holds that a strategy's halt or off switch stops no other strategy.

   Each run that reaches its steps writes a 1 to the promotion check's `Ran` metric, and each refusal a 1 to its `Refused` metric, with the reason as the metric's one dimension. The promotion check is five CloudWatch alarms in paper's account, which `infra/modules/bootstrap` makes where an environment sets `promote_from`. One fires once 38 hours pass with no report, which only a night whose every slot sent none leaves, and only where its neighbours' reports sit far enough from it. A dropped night between a report at 12:45 UTC and one at 23:00 UTC the next day leaves 34 hours 15 minutes, which pages nothing. No bound pages on every dropped night and on no night that reported, because those two gaps overlap. Two nights that each report can sit 37 hours 45 minutes apart, from the first slot of one at 23:00 UTC to the last slot of the next at 12:45 UTC, so the bound is the first whole hour past that gap, and `tests/test_promote_paper.py` derives it from `promote.yml`'s crons. It reads `Ran` in hourly periods and fills an hour with no reading with 0, as the drift check's alarm on a missing result does. Its 38 periods span more than a day, so CloudWatch evaluates it once an hour, on data up to the top of the hour, and it pages between 38 and 39 hours after the last report, plus the few minutes after the hour before CloudWatch runs the check. One for each of four reasons fires on any refusal in the latest ten hours, so a refusal that repeats all night pages once that night, and one after ten quiet hours pages again. The day between nights is only a little over ten hours, and a late last run can fill it, so a refusal that repeats the next night, or another refusal under the same reason, may not page again. Its page's first line names the reason.

   1. `blocked`: a rollback blocked the digest in either bucket.
   2. `promotion-paused`: a person paused promotion to paper, and the pause stands.
   3. `read-failed`: a read of a bucket or of GitHub failed. A run that gave paper a release while a sample's record could not be read reports it too.
   4. `check-failed`: the attestation, the deploy record or the apply failed a check, paper's pin naming no digest, shadow's pin missing or naming no digest, a shadow session whose plan and stop name different releases, or whose comparison names a decision its plan does not, paper's promotion record of the digest naming another digest or owing an open sample no replay, or shadow's deploy record of the digest or of the pinned one missing, naming another digest or naming no time, the record or pin write failed, or the job's own code raised.

   A digest that waits pages nothing, and environment rule 2's comparison pages an unexplained difference itself.

3. **A digest has run in an environment** when a run there recorded it in its plan, and that run's decisions finished without a "release changed" or restart-limit halt.

4. **A pin is a bare digest, read once a session, and a rollback blocks the digest it replaced.** Each pin is a blob in its own environment's bucket holding only a `sha256:` digest in its `digest` field, and the VM builds `ghcr.io/l3a0/ithildin-runtime@` and the digest itself, refusing anything else.

   Before the run's units start, whatever named the digest, a pin or a run's plan, the VM makes three checks on it.

   1. Its attestation names the publishing workflow's signer, `.github/workflows/sign.yml`, on `refs/heads/main`, verified from the bundle stored beside the image so the VM needs no GitHub credential, against a trusted root, an expected signer and a pinned verifier that ship in the VM's image rather than in the registry the image came from.
   2. The environment holds a deploy record or a promotion record for it. A digest that has only run there, with neither record, is refused, and admitting one is deferred, as [#323's plan audit](https://github.com/l3a0/ithildin-runtime/issues/323#issuecomment-7331504915) says. No environment needs more today, because every pin shadow has held came with a deploy record, and none expires.
   3. No block record in the environment's bucket names it. A block read that fails refuses, rather than reading as no block.

   A digest that fails any check halts the session with "release pin not trusted" and alarms. The checks run here because a pin is a plain S3 write, so a check inside a tool can be skipped by writing the pin directly.

   The VM resolves the pin once at each start of the run into the pin file in memory-backed storage, and every unit start and restart that session uses it, so a restart on the same VM reaches no outside service. A replacement VM that starts mid-session runs the release the run's plan names, so a pin moved since the session started waits for the next session, as [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) says. A VM that finds its pin missing or unreadable fails its unit with "release pin missing or unreadable", which the host's `OnFailure` handler sends.

   A rollback is `ithildin pin set`, which writes an earlier digest the environment holds a deploy or promotion record for, and a block record for the digest it replaced, both in the bucket of the environment it rolls back. It is also how a pin goes forward again, once the owner lifts that digest's block with `ithildin pin unblock`. The promotion job reads the block records in shadow's bucket and in paper's, and refuses a digest blocked in either. A block read that fails refuses the promotion and alarms, rather than reading as no block. So no promotion puts the rolled-back digest back in either environment. A block covers that one digest only. The owner's next merge builds a new digest, which can carry the same faulty code, and the promotion job promotes it to paper that night. Nothing that stops paper holds that promotion back, a kill switch pulled for the rollback included. So on paper the owner pauses promotion before the pin moves, with `ithildin promotion pause`, and lifts the pause once a fix has merged and shadow has run it. The pause is one record in paper's bucket, `release/promotion-pause.json`, naming who set it, when and why. While it stands, every run of the promotion job that reaches step 8 refuses there, under the reason `promotion-paused`, which pages. A run that ends before step 8, because paper already holds shadow's digest or the digest waits, reports no refusal, so it pages nothing, and the alarm may not page again on later nights while it stays set, so a person reads the pause's record rather than the pages to learn whether one stands. A pause that lands after a run's step 8 does not stop that run. `ithildin promotion resume` lifts it by deleting the record on the tag it read, so a pause set again in between stays. The job reads the pause by listing its one key, so the promotion role needs no grant of its own, and a listing that fails refuses under `read-failed`. A pause stops neither paper's trading nor shadow's deploys. Only the owner's role may write or delete it, which the bucket's policy enforces.

   The owner or the operator runs `ithildin pin set` on shadow and paper. Only the owner moves live's pin, by hand.

5. **Each role reaches only its own environment's resources, by ARN and path, and on shadow by tag where EC2 names a resource only after creating it.** Each bucket's policy refuses every principal but that environment's own runtime, deploy, promotion, plan, apply and VM change roles, the owner's and the operator's, on shadow and paper the log shipper's role, and on live the drill job's role and the approved drill role, matched on `aws:PrincipalArn`, as [The runtime's credential does only what the rules need](#rule-5-the-runtimes-credential-does-only-what-the-rules-need) says.

   A deploy role may only put its own environment's pin, create its deploy record under `release/deploys/`, read its own deploy records back, which a re-run does, and read `release/blocked/`.

   The operator may put shadow's and paper's pin, and create-only block records and pin changes, and none of live's. Those are plain S3 writes, so the operator could write a pin without `ithildin pin set`, which is why the VM and the promotion job check every pin themselves. On the live bucket the operator may pull the switch, write a strategy's off switch, a new version over one that stands included, and read the log and state stores, as hard limit 1's one exception allows, and nothing else.

   The promotion role, `ithildin-paper-promotion`, may only do four things, each beside the step of the job that uses it, which `tests/test_shadow_bootstrap.py` holds.

   1. Put paper's pin, and create a promotion record, never over one that exists.
   2. List paper's bucket, which is how it reads the pause on promotion, and read paper's pin, promotion records and block records, and each registered sample's `opened.json` and `ended.json`. It reads nothing else of paper's account.
   3. List shadow's bucket, and read each run's stop record and plan, its comparison with a replay and that comparison's result, and shadow's pin, deploy records and block records. Shadow's bucket policy allows the same keys to the role alone, as its one grant across environments.
   4. Write the promotion check's namespace, `Ithildin/Promotion`.

   Neither bucket is listed under a prefix condition, because a missing key then answers 403 rather than 404, and the block read would fail on every digest no rollback blocked. The price is that the role can list the name of every key in both buckets.

   Each broker key sits under its environment's `/ithildin/<environment>/broker/`, granted to that environment's execution role by the parameter's full ARN. The refusals of [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store), which keep every role but execution's from reading a broker key, cover every broker path. Ping addresses and the address of the environment's own push topic sit apart, under `/ithildin/<environment>/heartbeat/`, and each environment holds only its checks' own UUID addresses, never the project's ping key, another environment's topic address or marketlake's.

   Each environment's worker roles trust only that environment's VM role, by its exact ARN. Every role but the owner's refuses two actions.

   1. `iam:PassRole` on every runtime role, apart from the VM change credential, and on shadow the apply credential, on the VM's role and the image build's role alone, for EC2, and apart from the apply credential of each environment where it instantiates a session-ready check, on that check's schedule role alone to Scheduler and its route role alone to EventBridge. The schedule's role can hold no identity grant beyond the namespace write, and the route's role none beyond the destination's invocation, whatever the apply writes. On shadow and paper, `infra/modules/bootstrap`, which each environment's bootstrap calls, holds both: a permissions boundary for each role, which the apply may create the role only with and may never write or remove, and an apply role whose IAM writes reach those two roles alone and attach no managed policy. On paper the apply role passes no VM role, since it is no VM change credential there, and paper's VM change role, `ithildin-paper-vm-change`, passes the VM's role and the image build's role alone, to EC2. No issue yet owns them on live.
   2. `sts:AssumeRole` on another environment's roles.

   Every VM and volume carries the tag `ithildin:environment` naming its environment, set in the call that creates it, and every principal but the owner's refuses to add, change or remove it once the VM or volume exists.

   EC2 gives a VPC, a subnet, a security group or a launch template its id only once it exists, so no grant can name one before the apply creates it. On shadow the VM's network and launch template carry that tag too, and `infra/shadow/bootstrap` lets the apply role change only EC2 resources that carry it set to `shadow`. The apply role may set the tag only in the call that creates a resource, and every shadow role refuses to add or change it afterwards, in any case of its key, or to remove any tag. So no shadow role can tag a resource made by hand into the apply role's reach. Paper's VM change credential holds the same grants under paper's tag, `ithildin:environment` set to `paper`, and every paper role refuses that tag the same way, apart from the promotion check's route role, which may only send its page. How live's credentials reach EC2 is [#11](https://github.com/l3a0/ithildin-runtime/issues/11)'s to settle.

   The price is that the apply role deletes none of the VM's network, its launch template or its group, and edits no tag on them. So a change that OpenTofu plans as a replacement or a removal, such as a new subnet range, stops shadow's apply job after its merge, before the job applies anything, and the owner deletes by hand from the owner's role each resource the refusal names, and the group first where it names the template, the subnet, the security group, the internet gateway or the VPC, then re-runs the stopped job, as [Roll back a bad apply on shadow](../what-a-person-runs.md#roll-back-a-bad-apply-on-shadow) says.

   Each role holds one inline policy and no attached one, so a pinned file can show everything it may do, with one exception. IAM refuses a role whose inline policies pass 10,240 characters, and a managed policy past 6,144, not counting white space. Shadow's apply role passes the first limit once it holds the VM's grants. So those grants, on the VM's network, its launch template, its image, its group and its refresh, sit in one managed policy, `ithildin-shadow-apply-vm`, which `infra/shadow/bootstrap` attaches to the apply role alone. Paper's VM change role holds the same grants, less the launch of Canonical's images, in `ithildin-paper-vm-change-vm`, which `infra/paper/bootstrap` attaches to that role alone. The refusals every role carries stay in its inline policy, and a refusal there holds across both. IAM checks these limits only when the owner applies the bootstrap, so the tests of `infra/modules/bootstrap`, which both bootstraps call, measure every permission policy of each environment against them with the longest bucket names S3 allows.

   The test role acts on the test bucket and test queues alone, with no SSM, EC2, IAM or EventBridge action, and carries the refusals of [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store), which keep it from reading a broker key. [#78](https://github.com/l3a0/ithildin-runtime/issues/78) builds the test bucket, the test queues and the test role.

   The tags and paths are this doc's proposal.

6. **GitHub's tokens reach a role only from one workflow file on `main`.** The repository's OIDC subject template includes `context`, which carries `environment:<name>` for a job that runs in a GitHub environment, and the `job_workflow_ref` of the workflow file the job is written in, which for a job of a reusable workflow is the called file, such as `sign.yml`, rather than its caller. Each deploy, promotion, publish, plan, apply, VM change and approved drill role's trust matches both exactly: its own GitHub environment, and its one workflow file on `refs/heads/main`. The approved drill role's environment is live's deploy environment, the one that names live's reviewer, and its workflow starts only by `workflow_dispatch`. The test job runs in no deploy environment, so its token matches none of those roles.

   The deploy, promotion and infrastructure workflows have no `pull_request_target`, `workflow_run`, `issues` or `issue_comment` trigger, check out only the commit that started them, and read no event payload. Each GitHub environment's branch rule names `main` alone, with no tag rule.

   A workflow lint, `tests/test_workflow_rules.py`, runs in the required `test` check and fails a workflow that breaks these rules: one that sets no `permissions` at its top or grants a write there, a job that holds a write or a token, or runs in a GitHub environment, which its list does not name with exactly those scopes and that environment, such a job that can run on more than a push or a dispatch on `main`, a workflow holding such a job that runs on anything but a push to `main`, a dispatch, a call or a pull request, a trigger of the four above in any workflow, a job that calls a workflow from another repository, such a job that runs in a container or service image, an action not pinned to a commit, or a checkout that keeps its token. It lists the triggers and the job conditions it allows rather than those it refuses, because many events run `main`'s code on a stranger's act, and it matches each condition as whole text, so a reworded condition is a change to the lint too. Two scheduled workflows that hold a token are on its list of scheduled workflows, `promote.yml` with its one job and `drift.yml` with its three, one per environment. Each runs on its schedule and a dispatch with no inputs, and nothing else, and each of its jobs runs only on a schedule or a dispatch on `main`. It names two older workflows it cannot fail, each with its reason: `ci.yml`, whose actions are pinned by version, whose checkouts keep their token, and which holds no token, no write and no environment, and `board.yml`, the build board's caller, whose triggers are `issues`, `issue_comment` and `workflow_run` of the four above, beside a schedule and a dispatch, never `pull_request_target`, and which the lint holds to exactly that set, whose one job calls the template's workflow by commit, and whose token reaches Pages alone.

   The test role trusts one workflow on `refs/heads/main`, each scheduled read-only role trusts one workflow and one event on `main`, and such a job never runs on `pull_request_target` or `workflow_run`.

   So a workflow added later on `main`, such as the board's, cannot reach these roles.

7. **The environment is read once, at the edge.** The release carries one table naming each environment's bucket, key paths, deployments, account aliases and each account's VM group, with each alias in exactly one environment. The mapping from an alias to a broker account stays under the environment's parameter path, because the image and the repository are public.

   The provisioning step that [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store) runs at boot writes four things to the VM's memory-backed storage.

   1. The environment's name.
   2. Its credentials.
   3. Its ping addresses.
   4. Its own push topic's address.

   So the `OnFailure` handler needs no SSM call while the host fails. None of them goes into a unit's settings, which `systemctl show` lets any user read. Only `runtime`'s entry points read them, and turn them into adapter arguments, so a module gets a `BlobStore`, a broker and an alert adapter and never the environment's name.

   The mode follows from the environment, and the supervisor halts on a plan whose mode differs from its environment's.

   Each environment downloads into its own mirror with its own read-only credential for marketlake's bucket. Each environment's EventBridge rules match only its own bucket's events, and each queue's policy admits only those rules, so no event crosses environments.

8. **The `ithildin` tool finds the environment from the account.** It looks the account up in the same table, and a halt's id carries its deployment, so a command reaches the bucket that account lives in. It refuses an account the table does not name. So a switch pull for a live account cannot land in the paper bucket, and the pull stays one command.

#### Environment rule 9: every running environment has its own heartbeat check

**Every running environment has its own heartbeat check, and the pipeline has a CloudWatch alarm.** Each deployment gets a check on healthchecks.io named after its environment and deployment, whose description carries the first command to run, its runbook row and the broker's console, and says to read the host's journal for a refused push, so the push on a phone says what to do. [What each reason of a withheld ping asks](../halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) says what to read, since the forwarder writes no line of its own for a refusal. The promotion job reports each run that reaches its steps to a CloudWatch alarm of its own, so a dropped schedule alarms.

##### How many heartbeat checks there are

Test needs no check, because a failed CI run is its alarm. Slice 1 runs one deployment in each of shadow and paper, and live runs one once it is built at the live gate, so that is one check each, and each portfolio added on the way to 10x adds a check, a change of configuration.

##### Who can pause a heartbeat check

The checks sit in marketlake's healthchecks.io project, so the runbook on [#11](https://github.com/l3a0/ithildin-runtime/issues/11) confirms that marketlake holds only ping addresses there, and no API key that could pause a check. No job or VM of the runtime's holds an API key of that project, so none can read or change a check beyond pinging its own.

##### What the session-ready check catches

Each environment also gets a session-ready check in CloudWatch, due at the session timer plus a margin. The supervisor reports to it once it has written or read the plan and has heard the plan's own event. So a VM that never booted, or an event path dead since the open, alarms in the morning rather than after the cutoff. The report waits for the plan's event once the supervisor hears it, which [#288](https://github.com/l3a0/ithildin-runtime/issues/288) builds, and until then it goes once the plan is stored or read.

A CloudWatch alarm follows UTC and knows no weekday, so an alarm that treated every period with no data as a failure would page each night and each weekend, when no supervisor runs. So `infra/modules/session_ready` makes the check due in three steps, and treats a missed report, rather than a period with no data, as the failure.

1. An EventBridge Scheduler schedule writes a 0 to the deployment's `Ready` metric on every weekday at the timer plus the margin, in New York time, and a 1 to its `Pulse` metric. `runtime/deployment.py` gives that time as 09:30, half an hour after a 09:00 timer.
2. The supervisor writes a 1 to the `Ready` metric each minute, from the moment its plan is stored or read until it ends.
3. The alarm reads each five minutes' largest value and fires below 1. A period with no data counts as healthy.

So the due period holds the 0 and no 1 only when no supervisor is ready. The next period holds no data and the alarm returns to OK, so a second missed day changes its state again and pages again. A weekday market holiday runs a supervisor too, whose plan holds its ping-only entry, so it reports and nothing pages.

A schedule that stops writing would leave every period empty and the check silent. So a second alarm counts the `Pulse` values in each hour of the latest four days, fills an hour with none with 0, and fires once all 96 hours read 0. Friday's pulse to Monday's is 72 hours, and 73 across November's clock change, which three days would not cover, so four do. A schedule that stops writing pages within an hour after four days have passed since its last pulse, because CloudWatch evaluates an alarm that spans more than a day once an hour, on data up to the top of the hour. Four daily spans with no fill could stay `OK` past that, because CloudWatch judges by older real readings it fetches beyond them, as the drift check's alarm on a missing result did. Until then a missed morning goes unpaged, and the dead-man check still pages a dead VM at its own time. The schedule sits in a group of its own, because Scheduler names the group when it assumes the schedule's role, so the role's trust names that group.

Each alarm has an EventBridge rule of its own that carries its change to ALARM to the environment's push topic, through an API destination the owner creates by hand once per environment, which the module names by its ARN. OpenTofu reads every attribute of a resource it manages into its state, so the module manages neither the destination, which holds the topic's address, nor its connection. [Write the session-ready route's address](../what-a-person-runs.md#write-the-session-ready-routes-address) gives the owner's steps.

Besides the first alarm, five pieces carry a cost or a step for the owner: the schedule, its role, which the apply passes to Scheduler, the route's role, which the apply passes to EventBridge, the schedule's own alarm, and the destination's connection, whose key EventBridge keeps in a secret billed at about $0.40 a month. The owner's hand step creates two resources, once per environment.

#### Environment rule 9: how each check reaches the owner

The deployment checks stay on healthchecks.io, outside AWS, because they must still page during an AWS outage. The session-ready checks, the promotion check and the live drill check are [CloudWatch alarms](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/AlarmThatSendsEmail.html) that reach their environment's push topic by the EventBridge route. The promotion check's silence alarm and the live drill check treat missing data as a failure. A session-ready check pages on a missed morning report, and on a schedule of its own that has stopped writing, as [What the session-ready check catches](#what-the-session-ready-check-catches) says. That keeps marketlake's shared healthchecks.io project at 12 checks, marketlake's nine and the three deployment checks, of the free plan's 20, under the 75% limit of 15. The count is the shared project's, so a check either repository adds moves it.

**Table:** How each check reaches the owner

| Check | Push | Email |
| --- | --- | --- |
| A deployment's dead-man check | Its environment's push topic, by healthchecks.io's ntfy integration for that environment | healthchecks.io's email integration |
| A session-ready check | Its environment's push topic, by the EventBridge route | None |
| The promotion check | Its environment's push topic, by the EventBridge route | An SNS topic, on every firing |
| The live drill check | Its environment's push topic, by the EventBridge route | An SNS topic, on every firing |

The figure below is a C4 container diagram.

```mermaid
flowchart LR
    deadman["A deployment's dead-man check"]
    ready["A session-ready check"]
    promo["The promotion check"]
    drill["The live drill check"]
    hc["healthchecks.io's integrations"]
    rule["EventBridge rule"]
    sns["SNS topic"]
    push["That environment's push topic, on ntfy"]
    dlq[("Dead-letter queue")]
    owner(["The owner's phone and inbox"])

    deadman --> hc
    ready --> rule
    promo --> rule
    drill --> rule
    promo --> sns
    drill --> sns
    hc -->|"push"| push
    hc -->|"email"| owner
    rule --> push
    rule -.->|"a refused push"| dlq
    push --> owner
    sns -->|"email"| owner
```

A [drill](../halts-and-drills.md#drills-with-no-alarm) confirms that a push arrives on each environment's push topic, because the phone subscribes to each of the three by hand and a dead subscription looks like silence.

#### Environment rule 9: email on two checks

The promotion check and the live drill check each have a second alarm action, an email through an SNS topic.

##### Which accounts send the email

Paper's account holds the promotion check, and, as this doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), live's holds the live drill check, so shadow holds neither alarm. Test's account holds one topic, `ithildin-test-alarms`, and shadow's holds one, `ithildin-shadow-alarms`, and each carries only its account's budget alarm, as [Set up the test environment](../what-a-person-runs.md#set-up-the-test-environment) and [Set up the shadow environment](../what-a-person-runs.md#set-up-the-shadow-environment) say. Paper's holds `ithildin-paper-alarms`, which carries its budget alarm and the promotion check's email, and its policy admits the promotion check's five alarms by name beside the account's budgets.

##### How the email route is set up

Four things hold for the email.

1. There is one SNS topic per AWS account, and it needs no new credential.
2. The email goes out on every firing, not only when a push fails, so it also covers a fault on the route to ntfy.
3. The owner writes each email subscription by hand, so the address enters no tracked file and no OpenTofu state.
4. A subscription [sends nothing until it is confirmed](https://docs.aws.amazon.com/sns/latest/dg/sns-email-notifications.html).

   The owner confirms it with the AWS command line, passing `--authenticate-on-unsubscribe true`, once per account, in place of the emailed link's click, by the steps in [Confirm an alarm email subscription](../what-a-person-runs.md#confirm-an-alarm-email-subscription). So [cancelling it needs an AWS sign-in](https://docs.aws.amazon.com/sns/latest/api/API_ConfirmSubscription.html), and a stray click or a mail scanner cannot end the route through the link in an alert.

   A [drill](../halts-and-drills.md#drills-with-no-alarm) confirms that it was confirmed that way and that an email arrives.

##### What the two services and the hand-set email cost

Keeping checks on two services and adding email by hand has five prices.

1. Alerts are set up in two places.
2. The CloudWatch alarms go quiet with AWS, and so does their email.
3. The session-ready pages have no email path.
4. The phone's three subscriptions and each email subscription's confirmation are hand steps that a drill has to watch. The email itself costs nothing at this volume, since [SNS's FAQ](https://aws.amazon.com/sns/faqs/) states no charge for the first 1,000 email notifications each month.
5. A subscription lost after a drill, to a signed removal, a replaced topic or a change on the phone, sends nothing until that drill's next run finds it, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds that drill's turn on shadow and paper.

#### Environment rule 9: what each CloudWatch check guarantees

This doc proposes, for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), what each CloudWatch check guarantees, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds how.

1. It pages for a report due and missed, stays quiet on a day none is due, and pages again on the next due day it misses.

   A due time moves with an early close where the report's own time does, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) says which.

   A schedule it cannot read, or one that is empty or has run out, pages. On the promotion check and the live drill check, each of those pages also sends the email.

   CloudWatch [runs an alarm's actions](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/AlarmThatSendsEmail.html) and [sends its state-change event](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-and-eventbridge.html) only when the alarm changes state. So an alarm still in alarm on a second missed day sends neither, and [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds how a repeat reaches both routes.
2. Its reporter's grant names the check's namespace and no other, the narrowest a CloudWatch metric write allows, so it reaches every metric in that namespace.
3. An EventBridge rule carries the alarm's change to that environment's push topic, and the page carries the three lines [From an alarm to a command](../what-a-person-runs.md#from-an-alarm-to-a-command) requires. The email carries the same three lines.

   1. The first line names the environment, the account, the decision and the reason.
   2. The second line is the command to run first.
   3. The third line names the alarm's row in [Every alarm and its drill](../halts-and-drills.md#every-alarm-and-its-drill).

4. A push the topic refuses stays on the rule's dead-letter queue.

   On the promotion check and the live drill check the email still reaches the owner, while the subscription lives.

   For every other page on the push route, [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds how the owner learns of it. Monitoring's own pushes and the forwarder's reach the owner another way when the topic refuses them: monitoring withholds its dead-man ping while a page it claimed is owed, and from each refusal the forwarder marks, or each push of its own refused with no claim behind it, until it has recorded a withhold after it, then for an hour from that withhold, so healthchecks.io's check pages through its own route, as [Alarms on operations](../halts-and-drills.md#alarms-on-operations) says. A refusal that lands while the check is already down brings no page of its own, which [What each reason of a withheld ping asks](../halts-and-drills.md#what-each-reason-of-a-withheld-ping-asks) says how to read for. A monitoring that is down sends no ping, which pages the same way.
5. Each SNS topic's policy admits only its own account's alarm of the two.

#### Environment rule 10: what the drills check

**Every drill that depends on an environment's own resources runs in each environment that has them.** These are:

- the dead-man check
- the session-ready check
- the host's `OnFailure` handler
- the Docker daemon
- the pin
- the bucket policy
- the key paths
- the metadata fence
- CloudTrail
- the operator's grants
- the event rules, queues and their policies
- the CloudWatch route to the push topic
- the SNS route to email where an environment has one
- the route that carries Auto Scaling's refresh and launch events to the alert channel ([An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms))

[Drills with no alarm](../halts-and-drills.md#drills-with-no-alarm) lists the drill that grows with each environment.

#### Environment rule 10: when drills run

##### When each environment runs its drills

**Table:** When each environment runs its drills

| Environment | When its drills run |
| --- | --- |
| Test | Drills that depend only on code run once, in test, and the drills whose Gate is before [#78](https://github.com/l3a0/ithildin-runtime/issues/78) or [#98](https://github.com/l3a0/ithildin-runtime/issues/98) closes run once before that issue closes |
| Shadow | Before paper's gate, which the Live step reads, and before a registered sample opens, for the records a sample's opening needs. [What a sample's opening asks of the drills](../halts-and-drills.md#what-a-samples-opening-asks-of-the-drills) names them, and they may be from an earlier release. Paper starts and runs without them while no registered sample is open, and its runs are then exploratory, as [How a drill counts toward a gate](../halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. Two drills each run once before the pull request under [#323](https://github.com/l3a0/ithildin-runtime/issues/323) that adds shadow's VM group merges, which starts shadow's sessions: the rollback drill and the release's rollback drill. The VM group's rollback drill runs once, as the first step after that merge, between sessions, as [Drill the VM group's rollback](../what-a-person-runs.md#drill-the-vm-groups-rollback) says. The budget alarm's drill runs once before [#332](https://github.com/l3a0/ithildin-runtime/issues/332) closes |
| Paper | Before paper's gate, which the Live step reads, and before a registered sample opens, for the records a sample's opening needs. [What a sample's opening asks of the drills](../halts-and-drills.md#what-a-samples-opening-asks-of-the-drills) names them, and they may be from an earlier release. Paper starts and runs without them while no registered sample is open, and its runs are then exploratory, as [How a drill counts toward a gate](../halts-and-drills.md#how-a-drill-counts-toward-a-gate) says. The budget alarm's drill runs once before [#427](https://github.com/l3a0/ithildin-runtime/issues/427) closes |
| Live | Before the owner switches, in a live session started with the kill switch already set. After the switch only while no live session is open: on a fixed schedule, and after any apply in the environment's account or any host patch |

##### How often each kind of drill runs

Drills that end in a clear only the owner can make or approve run once a month, and the rest run more often. After an apply on live the scheduled read-only checks run in the next [window between sessions](#how-a-drill-and-a-live-session-never-both-pass). The price is that an apply made while that window is shut can trade until the session ends before any of them reads what it changed. A new VM still runs its own checks before it serves, whatever the time, as [How a new VM proves itself before it serves](#how-a-new-vm-proves-itself-before-it-serves) says. The drills the owner clears or approves keep their monthly turn, with the time one takes recorded on paper.

##### How a drill and a live session never both pass

After the owner switches live on, a live drill, whether a job the owner approved or the read-only checks, starts only inside a window between sessions, and refuses while live's account lease is held. Two things hold inside that window.

1. No session is open.
2. The next session's scheduled start is more than a written bound away.

Before the switch, live's drills run in a live session started with the kill switch already set, as the table of when each environment's drills run says. A drill checks the window again before each step that changes live's state. The window's bound covers the longest drill, each drill job's `timeout-minutes` is below the bound, and a drill that runs past the bound pages the owner. A session's supervisor halts the run until whatever the last drill left behind checks clean.

So a drill never starts while a session is open or about to start, and what a drill left behind stops the next session until it checks clean. Live has no VM yet and no code checks the window yet, so the Live step builds the check from the rules below. The window holds back live's drills and its scheduled read-only checks, the [drift check](#how-the-drift-check-runs) among them. No apply or refresh waits for it, and neither do the checks a new VM runs before it serves. A scheduled read-only check that finds the window shut skips its turn, pages nothing and records no result, so its alarm on a missing result still covers a window that never opens. That alarm waits 24 hours for the drift check, and the window is shut for 13 on a weekday. A scheduled check that cannot read the window alarms, and so does every refusal of a drill the owner approved. The Live step settles how the drift check learns that the window is shut, because its role reads no stored object. Its alarm on a difference can clear while the window is shut, and that does not mean the difference is gone.

###### What a drill reads to find the window

A drill that cannot read whether a session is open, or cannot work out the next start, counts as outside the window and alarms.

The next start is the host's timer's next firing. The drill reads it from the timer's committed setting through `core`'s calendar function, the one that turns the timer's New York time into UTC under [Which clock a schedule follows, and how it becomes UTC](08-crosscutting-concepts.md#which-clock-a-schedule-follows-and-how-it-becomes-utc). So the drill and the timer never disagree across a change of daylight saving time or a holiday. No other schedule starts a session. A person can also start one by hand, and on live such a start waits until no drill runs, which the Live step's runbook will say.

###### How long the bound is

The bound is four hours, a starting figure worked out when applies waited for the window too. No live drill is built yet, so none has been timed. The Live step holds the figure to the longest drill's own limit, with a test.

The price is the window's length. On a weekday the window opens half an hour after the stop timer's 17:30 in New York and closes four hours before the next 09:00 start, so it runs from 18:00 to 05:00 New York time, 11 hours, against 15 with no bound. From Friday evening it stays open until 05:00 on Monday. A live drill that comes due after 05:00 New York time waits for the evening.

###### When a session counts as open

A session is open while its run's plan exists, its stop does not and the run's end has not passed by design.md's margin. The run's end is the later of its close and its plan's last ping-only entry, so a weekday market holiday's run, which has no close, counts as open until its ping has passed by that margin. That margin runs past the host's timer, and past the hour the supervisor waits beyond each item before it ends with exit code 4, so a run still reading the day's fills or still waiting counts as open, as [What a lease is and when it is held](../design.md#rule-9-what-a-lease-is-and-when-it-is-held) says.

Live's check reads that margin as half an hour past the later of the stop timer's firing and an hour past the run's end. It counts a run as open from the start timer's firing on its day, before its plan exists, because the supervisor writes the plan only after the timer starts it, and a drill that began in that gap would otherwise find no session. The price is that on a weekday the window stays closed from the start timer's firing until half an hour past the stop timer's, even where the environment's host does not run.

##### How an overdue drill reaches the owner

Each drill records when it last ran, and the job raises one overdue through the live drill check, where [#11](https://github.com/l3a0/ithildin-runtime/issues/11) holds how the drill's name reaches the page.

#### Environment rule 10: who runs them

A live drill's job runs unattended only the read-only checks, which change nothing, under a role that can assume no other. It reminds the owner when a drill that changes live's state is due. That drill runs as a job behind live's reviewer under the approved drill role, so the owner approves it rather than running it. Live's drills are paper's drill code, chosen by the environment table, and their scheduled job reports to a CloudWatch alarm of its own.

The owner approves every live drill that changes live's state, and only a run the owner approved pulls and clears the live switch in one. Such a drill reads back its own pull's and its own clear's journal entries before it ends, and without both it counts as not clean, which refuses the next session. No agent session starts or approves a drill on live. The one exception is the check of the operator's credential, which must run under the operator's role, so the owner runs it by hand, as [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store) and the drills page say.

#### Environment rule 10: how an environment's infrastructure is applied

Each environment's infrastructure is applied by a plan of its own. This doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11) that on shadow, paper and live the bucket's configuration is one the owner applies, because its settings are the owner's alone, apart from the routes, which the apply credential applies. In test both sit in one configuration the apply credential applies, because test lets it change the test bucket's settings. A bad apply rolls back by a revert commit that applies the previous configuration, which on shadow, paper and live never removes an event rule. In test, a rule that leaves the `rules` list of `infra/test/routes.json` goes on the next apply, and a reader's queues go with its entry in the `queues` list, because no release runs against test that still needs them. That environment's read-only checks run again after every apply, while live's drills the owner clears or approves keep their monthly turn.

##### What an apply puts on the host

Nothing deploys yet. When it does, the host's Unix users, unit files, firewall rules and memory-backed directories come from the environment's infrastructure plan, through the instance's launch configuration, and so do its SQS queues and its EventBridge rules, generated from the routes. A change to any of them is an apply, followed by that environment's read-only checks. A release whose routes need a new rule waits for that apply, because the session-start check refuses it.

##### Which credentials each runtime account holds

With detail this doc proposes for [#11](https://github.com/l3a0/ithildin-runtime/issues/11), each runtime account holds three credentials.

1. **The plan credential**, `ithildin-<environment>-drift`, is assumed only by the drift check's job in `.github/workflows/drift.yml` on `main`, in the environment's `<environment>-drift` GitHub environment, through the OIDC trust of [Four environments](#four-environments), which lets GitHub's tokens reach a role only from one workflow file on `main`. It reads what a plan compares. One refused read leaves the drift check with no result, so `tests/test_drift.py` checks the calls a plan is known to make for each resource a bootstrap declares, and fails on one this credential is refused.

   It holds neither `ReadOnlyAccess` nor any `ssm:Get*`, because merged code runs in that job, and either grant would let it read the environment's secrets. The one exception is each container's restart switch under `/ithildin/<environment>/restart/`, a String of `on` or `off` that the bootstrap declares, which it reads so a plan of the bootstrap can compare it. Reading them takes `ssm:DescribeParameters`, which AWS grants on no narrower resource than the account, so the role can list every parameter's name and description, and still no value but a switch's.

   A pull request's run holds no AWS credential.
2. **The apply credential** is assumed only by the apply job on `main`, in that environment's GitHub environment, once the owner's merge reaches `main`, and on live once the owner approves.

   On paper and live it holds no write on the launch template or the VM's role.
3. **The VM change credential**, on paper and live, is assumed only by a job in the `paper-vm` or `live-vm` GitHub environment, which admits only `main`. On paper that job follows the owner's merge with no second approval, and on live it waits for live's reviewer. It can change the launch template and pass the VM's role. On live, before it rolls a VM image back, it can also read whether a session is open, pull each account's switch, never clear it, and journal that pull, as [Rule 5](#rule-5-the-runtimes-credential-does-only-what-the-rules-need) grants. On paper it holds no such grant.

   Reach to the VM counts as reach to that environment's broker key. That is why it stays behind the owner's merge, and on live behind live's reviewer too, and why it is the one exception to the refusals that bind every principal ([A release is checked where it runs](../design.md#a-release-is-checked-where-it-runs-and-nothing-heals-by-hiding-a-fault)). Among those refusals, no role that applies the code may change who can act as the principal that may read a broker credential.

   On shadow, which holds no broker key, the apply credential does this.

The shadow account departs from this list too. It holds a plan credential, an apply credential and a deploy credential, and no VM change credential. Its plan credential is the drift check's role, `ithildin-shadow-drift`. Its apply job, `.github/workflows/infra.yml`'s `tofu apply (shadow)`, plans and applies `infra/shadow` with the apply credential, which carries the plan credential's limits, as test's does. Shadow holds no broker key, so its apply credential is also the VM change credential item 3 describes. It passes the VM's role and the image build's role, and builds the VM's image. A merge also applies the two roles of the check that pages when no session is ready on time, and a permissions boundary the owner applies limits what each may do, on shadow and on paper. Every other shadow role lives in `infra/shadow/bootstrap`, which the owner applies, so no merge can widen one. Paper's roles live in `infra/paper/bootstrap`, which calls the same module, `infra/modules/bootstrap`, so a grant written there reaches shadow and paper at once, each at the owner's apply.

The paper account departs from this list too. Paper holds no deploy credential, since only the promotion job writes its pin, and its apply credential passes no VM role and carries the refusal of VM changes that every other paper role carries, apart from the VM change credential and the promotion check's route role, which may only send its page. Its VM change credential is item 3's, `ithildin-paper-vm-change`. It trusts only `infra.yml` on `main` in the `paper-vm` GitHub environment, which admits only `main` and names no required reviewer, so the owner's merge is the only step before a run of it. The credential holds the VM grants shadow's apply credential holds, under paper's names, less the launch of Canonical's images, since every launch template paper makes names a baked image, and so it builds paper's VM image. It reads and writes only `infra/paper/vm`'s state, under its own key. Paper's VM job, `.github/workflows/infra.yml`'s `tofu apply (paper VM)`, plans and applies `infra/paper/vm` with it. The job runs for a dispatch from `main`, and for a push only where the push changes a file paper's VM reads, which a job before it with no token works out from the push's changes, so a merge that changes none starts no paper VM job. It applies only while its commit is `main`'s head, because a re-run started after a later merge would otherwise roll the VM back to older host files. Paper's apply job, `.github/workflows/infra.yml`'s `tofu apply (paper)`, plans and applies `infra/paper`'s queues and rules and paper's session-ready check with the apply credential, behind the same guard against a plan that removes a route as shadow's.

The test account departs from this list. It holds a plan credential, an apply credential and a test credential, and no VM change credential. Its apply job, `.github/workflows/infra.yml`'s, plans and applies with the apply credential, which carries the plan credential's limits: no `ReadOnlyAccess`, no `ssm:Get*`, and reads listed one by one. Test has no approval between plan and apply, and no job there needs to read without being able to write, so its plan credential is the drift check's role, `ithildin-test-drift`, which [#643](https://github.com/l3a0/ithildin-runtime/issues/643) builds, as [How the drift check runs](#how-the-drift-check-runs) says. The test credential is the `aws` job's, with the grants [#78](https://github.com/l3a0/ithildin-runtime/issues/78) lists.

##### How the drift check runs

The drift check compares each account with the code in `infra/` and pages the owner when they differ, so a change made by hand or a rollback that left the code behind is found within one run rather than at the next apply. It runs as each account's plan credential, `ithildin-<environment>-drift`, which can plan and cannot apply.

1. `.github/workflows/drift.yml` runs every 15 minutes, and on demand, one job per environment in that environment's `<environment>-drift` GitHub environment, which `scripts/setup-repo.sh` limits to `main`. The schedule and the bound of the alarm on a missing result live in one file, `infra/drift.json`, which a test holds the workflow and the alarm to. `infra/modules/drift/tests/drift.tftest.hcl` holds the alarm on a missing result to one hourly period for each hour of that bound and pins the settings of that alarm it names in `infra/modules/drift/main.tf`, each of which would silence, misdirect or add a page. It does not pin every setting CloudWatch accepts, such as an evaluation window, a warm-up or a region. `tests/test_drift.py` pins the bound itself, so a change to the bound or to a setting the test names fails a test. Only the drill for a missing result shows when CloudWatch really pages, so once any change to the bound or to that alarm is applied to each account the drill's drift part runs again, as the row [A scheduled check's result is missing past its bound](../halts-and-drills.md#alarms-on-operations) says.
2. The job plans every root of its environment with `-lock=false`, so it never takes a lock an apply waits on, and it never joins an apply's concurrency group. A difference in a root that an unfinished run of `infra.yml` on `main` is still to apply counts as no difference, because that apply's own changes can explain it. Each apply job holds back only the root it applies: `tofu apply (paper VM)` holds back `infra/paper/vm` alone. No workflow job holds back a bootstrap or a bucket root, which the owner applies from the laptop.
3. A root's lock file younger than three hours counts the same way, as an apply in flight. An older one is itself a difference, because no apply job runs that long, so a lock a cancelled apply left behind, or a laptop apply left waiting at its prompt, pages rather than hiding that root for good.
4. The next scheduled run after an apply is the check after the apply. It usually comes within 15 minutes, though GitHub can delay or drop a scheduled run, and the alarm on a missing result covers a run that never comes. On live the check will run only in the window between sessions, as [How a drill and a live session never both pass](#how-a-drill-and-a-live-session-never-both-pass) says, so an apply made there while the window is shut is checked once it opens.
5. It compares each VM group's launch template version, each VM's version and the template's newest version with the version the code makes, so a rollback that left the template ahead of the group is found, as [Why the group's template changes only when its refresh succeeds](#why-the-groups-template-changes-only-when-its-refresh-succeeds) says.
6. It writes each difference, by address and action and never by value, to the log group `/ithildin/<environment>/drift` in that account, which keeps it 30 days. Where a run stops before it has compared every root, it writes there a `No result:` line and any lines under it, the last lines of the failing tool's output or error as the tool printed them, or of the traceback where a tool's answer could not be read, which can name an ARN or an account. A run whose report or metric write fails may write no such line, or only part of the lines under it, and the job's summary says why. The job's public summary says pass, differences or no result, with how many roots it compared and why a run had no result. It leaves out how many differences there were, because a VM off its version adds one only while it runs, and whether paper's VM runs at night can show that a sample is open. Pass against differences still shows it where a VM runs an older version than the one its group names, which takes a change by hand. This doc proposes that the report is read in the account alone, which [#481](https://github.com/l3a0/ithildin-runtime/issues/481) puts to the owner.
7. It sends `Differences` on every run that reaches its report, before it writes the report, so a report that cannot be written still pages, and `Ran` only once every root was compared. An alarm on `Differences` pages that a difference was found, and an alarm on `Ran` that reads a missing value as breaching pages when no complete run has landed within `bound_hours`, 24 hours today. That alarm reads `Ran` in hourly periods, fills an hour with no reading with 0, and fires once every hour of the bound reads 0. Without the fill, CloudWatch fetches periods beyond the bound and, where they hold enough real readings, judges by those and ignores the missing-data setting, as [its page on missing data](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/alarms-and-missing-data.html) says. A single 24-hour period stayed `OK` that way through 48 hours with no run, which [#807](https://github.com/l3a0/ithildin-runtime/issues/807) measured. With the fill no hour is missing, so the last `Ran` leaves the alarm's window one bound after it lands. Each page is fixed text that names the log group, then the time and the reason CloudWatch gives for the alarm's change of state, so it carries nothing the report holds.
8. The job fails only when it has no result. A found difference pages through its alarm and leaves the job green, so GitHub does not mail a failure every 15 minutes until the difference is put right.

The figure below is a C4 dynamic diagram of one run in one environment.

```mermaid
sequenceDiagram
    participant W as drift.yml's job
    participant G as GitHub's API
    participant S as State bucket
    participant A as AWS account
    participant C as CloudWatch
    W->>G: lists the unfinished runs of infra.yml on main
    G-->>W: the roots their apply jobs are still to apply
    loop each root
        W->>S: reads the root's state and whether a lock is held
        W->>A: plans the root with -lock=false and reads its VM versions
    end
    W->>C: sends Differences
    W->>C: writes the report to /ithildin/#lt;environment#gt;/drift
    W->>C: sends Ran once every root was compared
    C-->>C: pages on a difference, or on no Ran within the bound
```

The data bucket's policy admits the drift role to the bucket's settings and the list of its keys, and refuses it every object, so the role reads no stored object, though it can list the keys' names, sizes and times. The state bucket is the one the bootstrap adopts as `aws_s3_bucket.state`, encrypted with S3's managed key, with one key for each root: `bootstrap` and the environment's own everywhere, `bucket` on shadow and paper, and `paper-vm` on paper. Its policy refuses every principal but the owner's role, the roles that apply and the drift role. The operator acts through the owner's role until another operator exists. The drills that test the two alarms are the row for a drift check that found a difference, in [Alarms on deployment and release](../halts-and-drills.md#alarms-on-deployment-and-release), and the row for a scheduled check's missing result, in [Alarms on operations](../halts-and-drills.md#alarms-on-operations).

##### Who approves an apply

Shadow's and paper's applies follow the owner's merge with no second approval, a change to paper's VM included, and live's is approved by the owner alone.

#### Environment rule 11: each environment has an AWS account of its own

**Each environment has an AWS account of its own.** Test, shadow, paper and live each run in an AWS account of their own, members of one organization, so an IAM mistake in one environment's account cannot reach another's, and the drill in [What the drills check](#environment-rule-10-what-the-drills-check) checks that every such try fails at the account's edge.

##### How the owner, the operator and the promotion job reach each account

The owner and the operator reach each account through a role of their own in it. The promotion job's one read of shadow's bucket crosses from paper's account through a statement in shadow's bucket policy naming the promotion role, limited to the records it judges.

##### Where the record of every account's API calls lives

An organization trail records every account's API calls in one place, for the drills that read CloudTrail. It writes them to a bucket in a log-archive account of its own, so no principal of a runtime account can change the record of its own calls. Three kinds of existing account fail as the home of that bucket.

1. **A runtime account** fails because its own principals could change a record kept there.
2. **The management account** fails because it holds no workload, as [The broker key lives in a secret store](#rule-3-the-broker-key-lives-in-a-secret-store) says of an account that holds nothing else.
3. **The journal replica's account** fails because it holds a different kind of data, the records a replay of the book needs.

#### The price of four environments

The first price is the VMs, at the figures in [How big each VM is](#how-big-each-vm-is), and their number grows in three stages.

**Table:** How many VMs the environments run

| When | VMs |
| --- | --- |
| Slice 1 | One per running environment, one for shadow and one for paper, each running two instances of each component and of the supervisor |
| Once live exists | A third |
| Once load calls for the cluster of [An environment scales out to a cluster of three VMs](#rule-11-an-environment-scales-out-to-a-cluster-of-three-vms) | Three VMs per environment |

Live's rules and drills here are designed now and built at the live gate, which slice 1 does not reach, and that deferral is written on [#11](https://github.com/l3a0/ithildin-runtime/issues/11).

The rest of the price comes in three parts.

1. Each environment also needs its own bucket, roles, heartbeat check, pin, rules and queues.
2. The deploy, promotion, plan, apply and VM change jobs hold AWS roles in a public repository's workflows, guarded by the trust rules of [Four environments](#four-environments), under which GitHub's tokens reach a role only from one workflow file on `main`.
3. The drills run once per environment and grow with each pair.
