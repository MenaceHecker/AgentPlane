C="$1"; REPO="$2"; SHA=a610103fa58d6cfd9bfdcb27cec7b73160c98af4
for name in release-on-cancel-true election-disabled; do
  W=$(mktemp -d /tmp/ap-control-$name.XXXXXX); git clone -q "$REPO" $W/src; cd $W/src; git checkout -q $SHA
  mkdir -p bin; cp -R "$REPO"/bin/controller-gen "$REPO"/bin/setup-envtest "$REPO"/bin/envtest-assets bin/
  git rev-parse HEAD^{tree} > $C/$name.tree-before
  shasum -a 256 internal/manager/manager.go > $C/$name.manager.go.sha256-before
  case $name in
   release-on-cancel-true) sed -i '' 's/mopts.LeaderElectionReleaseOnCancel = false/mopts.LeaderElectionReleaseOnCancel = true \/\/ CONTROL ONLY/' internal/manager/manager.go;;
   election-disabled) sed -i '' 's/if opts.DisableLeaderElection {/if true || opts.DisableLeaderElection { \/\/ CONTROL ONLY: election disabled/' internal/manager/manager.go;;
  esac
  git diff > $C/$name.patch.diff; git diff --stat > $C/$name.diff-stat.txt
  make test-envtest ENVTEST_K8S_VERSION=1.35.0 > $C/$name.envtest-1.35.0.log 2>&1; echo $? > $C/$name.envtest-1.35.0.exit
  git checkout -q -- internal/manager/manager.go
  shasum -a 256 internal/manager/manager.go > $C/$name.manager.go.sha256-after
  git status --short > $C/$name.status-after-restore.txt
  git diff --exit-code > /dev/null && echo "tree identical to tested source" > $C/$name.restore-verified.txt || echo "NOT RESTORED" > $C/$name.restore-verified.txt
done
echo done > $C/DONE
