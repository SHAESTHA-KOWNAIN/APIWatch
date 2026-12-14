# Task 3.0 verification on 14 December 2026

Consolidated replacement suites. Worker log clock in UTC. Expected timeout and worker loss messages retained.

```text
..........................dispatch [26, 1, 54, 68, 35, 116] 0.134 s
claim round 1 wins [40, 29, 34, 37, 45, 35, 37, 43] rejected 2100 7.499 s
claim round 2 wins [35, 30, 43, 35, 38, 47, 30, 42] rejected 2100 7.317 s
.siblings: 1 unique violation, failed transaction, rollback, reuse, blocked claim 0 rows
...............................................real TCP header timeout 1.001 s
...Disposable database removed, all development table fingerprints unchanged

77 passed in 19.45s

prefork parent 475 spike_bff8fa8a0317471a9a2cd79dcd41b7d4
ok b1564b71-4712-4234-9142-21273d1f15d6 2026-12-14T11:52:22.784327+00:00 hard 3 soft None
done 491 2026-12-14T11:52:24.843866+00:00 since publish 2.189
soft 66fdf9f9-64ba-420f-b960-36fb04d53c26 2026-12-14T11:52:24.873576+00:00 hard 5 soft 2
soft 491 2026-12-14T11:52:26.878830+00:00 since publish 2.008
start 491 2026-12-14T11:52:24.876887+00:00 since publish 0.006
soft elapsed 2.002
delay b9777dd7-dc66-469c-b134-bb4b79fcf0bd 2026-12-14T11:52:26.898859+00:00 hard 8 soft None
start 491 2026-12-14T11:52:26.902347+00:00 since publish 0.006
ok 58780467-9ca4-42ee-8212-da77052d9a19 2026-12-14T11:52:26.944007+00:00 hard 3 soft None
start 491 2026-12-14T11:52:31.410255+00:00 since publish 4.469
done 491 2026-12-14T11:52:31.411228+00:00 since publish 4.47
done 491 2026-12-14T11:52:31.403643+00:00 since publish 4.508
hard 45b294c9-afc5-41eb-b3b7-8c80a6432017 2026-12-14T11:52:31.427466+00:00 hard 3 soft None
blocking 491 2026-12-14T11:52:31.431399+00:00 since publish 0.006
reaped 491 2026-12-14T11:52:34.570054+00:00 after 3.139
ok d060a0f6-ea7d-407b-97e3-f5068bdc76f6 2026-12-14T11:52:34.574020+00:00 hard 3 soft None
done 503 2026-12-14T11:52:34.656018+00:00 since publish 0.085
kill 970e4633-aa59-4229-be19-ee7008d67152 2026-12-14T11:52:34.659245+00:00 hard 25 soft None
blocking 503 2026-12-14T11:52:34.716240+00:00 since publish 0.059
claimed 503 2026-12-14T11:52:34.715165+00:00 since publish 0.058
SIGKILL 503 2026-12-14T11:52:34.746881+00:00
redelivered-blocked 504 2026-12-14T11:52:34.906007+00:00 since publish 0.249
stop 6f0d357a-53e7-45cc-8d1a-58ebb82025e9 2026-12-14T11:52:34.917091+00:00 hard 3 soft None
blocking 504 2026-12-14T11:52:34.920405+00:00 since publish 0.005
SIGSTOP 504 2026-12-14T11:52:34.960138+00:00
reaped 504 2026-12-14T11:52:38.061691+00:00 after 3.141
ok c61321f7-ae81-471c-8d64-f6a86b994fd9 2026-12-14T11:52:38.065359+00:00 hard 3 soft None
done 505 2026-12-14T11:52:38.213485+00:00 since publish 0.151
deliveries hard/kill/stop [1, 2, 1]
ok 0114b198-35c2-4bf6-969a-5843bb982c46 2026-12-14T11:52:48.663506+00:00 hard 3 soft None
done 505 2026-12-14T11:52:48.666460+00:00 since publish 0.006
SIGCONT 505 2026-12-14T11:52:48.706675+00:00
[2026-12-14 11:52:26,878: WARNING/MainProcess] Soft time limit (2s) exceeded for spike.probe[66fdf9f9-64ba-420f-b960-36fb04d53c26]
[2026-12-14 11:52:34,437: ERROR/MainProcess] Hard time limit (3s) exceeded for spike.probe[45b294c9-afc5-41eb-b3b7-8c80a6432017]
[2026-12-14 11:52:34,546: ERROR/MainProcess] Process 'ForkPoolWorker-1' pid:491 exited with 'signal 9 (SIGKILL)'
[2026-12-14 11:52:34,752: ERROR/MainProcess] Process 'ForkPoolWorker-2' pid:503 exited with 'signal 9 (SIGKILL)'
[2026-12-14 11:52:34,764: ERROR/MainProcess] Task handler raised error: WorkerLostError('Worker exited prematurely: signal 9 (SIGKILL) Job: 6.')
billiard.exceptions.WorkerLostError: Worker exited prematurely: signal 9 (SIGKILL) Job: 6.
[2026-12-14 11:52:37,924: ERROR/MainProcess] Hard time limit (3s) exceeded for spike.probe[6f0d357a-53e7-45cc-8d1a-58ebb82025e9]
[2026-12-14 11:52:38,033: ERROR/MainProcess] Process 'ForkPoolWorker-3' pid:504 exited with 'signal 9 (SIGKILL)'
parent exited 0
PASS prefork matrix
Disposable database removed, all development table fingerprints unchanged
```
