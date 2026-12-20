#!/usr/bin/env python3
"""P2-T2 focused mutation controls.

Each mutant is applied to a disposable copy of the worktree (the real files are never edited), compiled, and run
against NAMED behavioral tests only (go test -run). A mutant is DETECTED when it compiles and at least one named
test fails. The full gateway/cmd suites run once before and once after. Source hashes are compared before and after.

  python3 -B -I mutation_controls.py --repo REPO --out DIR
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

FILES = ["internal/gateway/identity.go", "internal/gateway/client.go", "internal/gateway/handler.go",
         "internal/gateway/config.go", "cmd/gateway/main.go"]
ID = "internal/gateway/identity.go"
CL = "internal/gateway/client.go"
HD = "internal/gateway/handler.go"
CF = "internal/gateway/config.go"
MN = "cmd/gateway/main.go"
PKG = "./internal/gateway"
CMD = "./cmd/gateway"

M = []  # (name, [(file, old, new)], package, run regex)


def mutant(name, edits, pkg, run):
    M.append((name, edits, pkg, run))


mutant("omit response-audience validation", [(ID, "if !st.Authenticated || !containsString(st.Audiences, Audience) {", "if !st.Authenticated {")], PKG, "TestTokenReviewClassification|TestTokenReviewDoesNotUseEchoedRequestAudience")
mutant("accept empty audiences", [(ID, "if !st.Authenticated || !containsString(st.Audiences, Audience) {", "if !st.Authenticated || (len(st.Audiences) > 0 && !containsString(st.Audiences, Audience)) {")], PKG, "TestTokenReviewClassification|TestTokenReviewDoesNotUseEchoedRequestAudience")
mutant("ignore TokenReview status.error", [(ID, 'if err != nil || st == nil || st.Error != "" {', "if err != nil || st == nil {")], PKG, "TestTokenReviewClassification|TestInClusterRealClientDeniesWhatTheWorldDenies")
mutant("omit ServiceAccount UID comparison", [(ID, "|| string(sa.UID) != userUID {", "{")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable|TestIdentityNoCacheAcrossObjectChanges|TestInClusterRealClientDeniesWhatTheWorldDenies")
mutant("omit Tenant UID check against the namespace label", [(ID, "|| string(tenant.UID) != tenantUID {", "{")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("omit namespace tenant-uid label requirement", [(ID, 'if nsObj.Labels[labelTenant] != ns || tenantUID == "" {', "if nsObj.Labels[labelTenant] != ns {")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("omit ServiceAccount controller-owner check", [(ID, "if !controlledBy(sa.OwnerReferences, agent) {", "if false && !controlledBy(sa.OwnerReferences, agent) {")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable|TestMappingExtraLabelsAndNonControllerRefsDoNotConfer")
mutant("omit ServiceAccount child-label check", [(ID, "if l[labelTenant] != tenant.Name || l[labelTenantUID] != string(tenant.UID) ||\n\t\tl[labelAgent] != agent.Name || l[labelAgentUID] != string(agent.UID) {", "_ = l\n\tif false {")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable|TestMappingExtraLabelsAndNonControllerRefsDoNotConfer")
mutant("omit only the agent-uid label comparison", [(ID, " || l[labelAgentUID] != string(agent.UID) {", " {")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("accept ambiguous controller owners", [(ID, "\t\t\t\treturn false // ambiguous\n", "\t\t\t\tcontinue\n")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("omit namespace Active-phase check", [(ID, " || nsObj.Status.Phase != corev1.NamespaceActive {", " {")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("omit deletion check on every object", [(ID, "m.GetUID() != \"\" && m.GetDeletionTimestamp() == nil", "m.GetUID() != \"\"")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("omit empty-UID check on every object", [(ID, "m.GetUID() != \"\" && m.GetDeletionTimestamp() == nil", "m.GetDeletionTimestamp() == nil")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable")
mutant("accept a non-canonical principal (extra components)", [(ID, "len(parts) != 2 ||", "len(parts) < 2 ||")], PKG, "TestIdentityPrincipalMustBeCanonical")
mutant("accept an empty TokenReview user UID", [(ID, '	if !ok || st.User.UID == "" {', "	if !ok {")], PKG, "TestTokenReviewClassification")
mutant("NotFound is unavailable instead of forbidden", [(ID, "if apierrors.IsNotFound(err) {\n\t\treturn ErrForbidden\n\t}", "if apierrors.IsNotFound(err) && false {\n\t\treturn ErrForbidden\n\t}")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable|TestInClusterRealClientDeniesWhatTheWorldDenies")
mutant("every read failure is forbidden", [(ID, "return ErrUnavailable\n}\n\nfunc live(", "return ErrForbidden\n}\n\nfunc live(")], PKG, "TestMappingEveryDefectIsForbiddenOrUnavailable|TestInClusterHTTPFailuresAreUnavailableOnEveryOperation")
mutant("trust a request header as identity", [(HD, "_, err := h.ident.Identify(r.Context(), token)", 'var err error\n\tif r.Header.Get("X-Tenant") == "" {\n\t\t_, err = h.ident.Identify(r.Context(), token)\n\t}')], PKG, "TestIdentityNoRequestFieldEstablishesIdentity")
mutant("reuse a prior positive mapping (cache by token)", [
    (ID, "type Authenticator struct{ api API }", "type Authenticator struct {\n\tapi  API\n\tseen map[string]Identity\n}"),
    (ID, "func NewAuthenticator(api API) *Authenticator { return &Authenticator{api: api} }", "func NewAuthenticator(api API) *Authenticator {\n\treturn &Authenticator{api: api, seen: map[string]Identity{}}\n}"),
    (ID, "\tst, err := a.api.Review(ctx, token)\n", "\tif id, ok := a.seen[token]; ok {\n\t\treturn id, nil\n\t}\n\tst, err := a.api.Review(ctx, token)\n"),
    (ID, "\treturn a.mapObjects(ctx, ns, sa, st.User.UID)\n", "\tid, err := a.mapObjects(ctx, ns, sa, st.User.UID)\n\tif err == nil {\n\t\ta.seen[token] = id\n\t}\n\treturn id, err\n"),
], PKG, "TestIdentityNoCacheAcrossObjectChanges|TestIdentityEndToEndThroughTheAuthenticatorWithoutCaching")
mutant("ignore caller cancellation and deadline", [(CL, "ctx, cancel := context.WithTimeout(ctx, b.Timeout)", "ctx, cancel := context.WithTimeout(context.Background(), b.Timeout)")], PKG, "TestInClusterCallerCancellationStopsTheOperation|TestInClusterEarlierCallerDeadlineWinsOverTheDefault")
mutant("no whole-operation timeout", [(CL, "ctx, cancel := context.WithTimeout(ctx, b.Timeout)", "ctx, cancel := context.WithCancel(ctx)")], PKG, "TestInClusterWholeOperationDeadlineAcrossTheLookupSequence|TestInClusterRetryAfterStaysInsideTheDeadline")
mutant("grant a result that completed after the deadline", [(CL, "if err == nil && ctx.Err() != nil {", "if false {")], PKG, "TestInClusterBoundedIdentifierNeverGrantsAfterTheDeadline")
mutant("nil authenticator or API is permissive", [(ID, 'if a == nil || a.api == nil || token == "" {\n\t\treturn Identity{}, ErrUnavailable', 'if a == nil || a.api == nil || token == "" {\n\t\treturn wantedIdentityForMutation(), nil')], PKG, "TestIdentityNilAndEmptyInputsFailClosed|TestIdentityNilAuthenticatorBehindTheHandlerFailsClosed")
mutant("an unclassified identity error is admitted", [(HD, "\tdefault: // ErrUnavailable and anything unclassified fail closed as unavailable\n\t\th.errorResponse(w, r, http.StatusServiceUnavailable, \"identity_unavailable\", msgIdentity, \"\")", "\tdefault:\n\t\th.errorResponse(w, r, http.StatusServiceUnavailable, \"audit_unavailable\", msgAudit, \"\")")], PKG, "TestIdentityHandlerOutcomesOnBothOperationsValidateAgainstTheContract")
mutant("read the body before refusing", [(HD, "\ttoken, ok := bearerCredential(r.Header.Values(\"Authorization\"))", "\t_, _ = io.Copy(io.Discard, r.Body)\n\ttoken, ok := bearerCredential(r.Header.Values(\"Authorization\"))")], PKG, "TestIdentityHandlerOutcomesOnBothOperationsValidateAgainstTheContract|TestIdentitySyntaxRoutesMethodsAndProbesNeverReachTheIdentifier|TestIdentityEndToEndThroughTheAuthenticatorWithoutCaching")
mutant("readiness becomes true with a working identity stage", [(HD, '		h.probe(w, r, http.StatusServiceUnavailable, "not ready\\n")', '		if h.ident != nil {\n\t\t\th.probe(w, r, http.StatusOK, "ready\\n")\n\t\t\treturn\n\t\t}\n\t\th.probe(w, r, http.StatusServiceUnavailable, "not ready\\n")')], PKG, "TestIdentityReadinessStaysFalseWithAWorkingIdentityStage")
mutant("admit a successful response for a mapped identity", [(HD, '		h.errorResponse(w, r, http.StatusServiceUnavailable, "audit_unavailable", msgAudit, "")\n	case errors.Is(err, ErrUnauthenticated):', '		w.WriteHeader(http.StatusOK)\n	case errors.Is(err, ErrUnauthenticated):')], PKG, "TestIdentityHandlerOutcomesOnBothOperationsValidateAgainstTheContract|TestIdentityEndToEndThroughTheAuthenticatorWithoutCaching")
mutant("call the identifier for a malformed credential", [(HD, "\ttoken, ok := bearerCredential(r.Header.Values(\"Authorization\"))\n\tif !ok {", "\ttoken, _ := bearerCredential(r.Header.Values(\"Authorization\"))\n\tvar ok = true\n\tif !ok {")], PKG, "TestIdentitySyntaxRoutesMethodsAndProbesNeverReachTheIdentifier")
mutant("send the TokenReview without an audience", [(CL, "Audiences: []string{Audience}}}", "}}")], PKG, "TestInClusterWireSerializationCredentialSeparationAndTrace")
mutant("send a different audience", [(CL, "Audiences: []string{Audience}}}", 'Audiences: []string{"https://kubernetes.default.svc"}}}')], PKG, "TestInClusterWireSerializationCredentialSeparationAndTrace")
mutant("follow redirects", [(CL, "httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }", "_ = 0")], PKG, "TestInClusterRedirectsAreRefusedAndTheDestinationIsUntouched")
mutant("use the environment proxy", [(CL, "cfg.Proxy = func(*http.Request) (*url.URL, error) { return nil, nil }", "_ = url.URL{}")], PKG, "TestInClusterEnvironmentProxyIsNeverUsed")
mutant("allow a plaintext API host", [(CL, 'u.Scheme != "https" ||', "")], PKG, "TestInClusterConfigurationRequirements")
mutant("allow insecure TLS", [(CL, "if c.Insecure || t.Insecure || t.CAFile == \"\" {", "if t.CAFile == \"\" {")], PKG, "TestInClusterConfigurationRequirements")
mutant("do not require a usable CA", [(CL, "if err != nil || !x509.NewCertPool().AppendCertsFromPEM(pem) {", "if false && err != nil || !x509.NewCertPool().AppendCertsFromPEM(pem) && false {")], PKG, "TestInClusterConfigurationRequirements")
mutant("do not require a nonempty token file", [(CL, "if err != nil || strings.TrimSpace(string(tok)) == \"\" {", "_ = strings.TrimSpace\n\t_ = tok\n\tif err != nil {")], PKG, "TestInClusterConfigurationRequirements")
mutant("allow an exec credential plugin", [(CL, "if c.ExecProvider != nil || c.AuthProvider != nil ||", "if c.AuthProvider != nil ||")], PKG, "TestInClusterConfigurationRequirements")
mutant("print API warning headers", [(CL, "cfg.WarningHandler = rest.NoWarnings{}", "_ = 0")], PKG, "TestInClusterWarningHeadersAndErrorTextAreNeverLogged")
mutant("never close the owned idle connections", [(CL, "utilnet.CloseIdleConnectionsFor(c.http.Transport)", "_ = utilnet.CloseIdleConnectionsFor")], PKG, "TestInClusterCloseReleasesIdleConnections")
mutant("bypass the established in-cluster loader", [(CL, "cfg, err := inClusterConfig()", "cfg, err := rest.InClusterConfig()")], PKG, "TestInClusterUsesTheEstablishedLoader")
mutant("accept any identity mode", [(CF, 'if cfg.IdentityMode != IdentityUnavailable && cfg.IdentityMode != IdentityInCluster {', "if false {")], PKG, "TestIdentityModeFlagDefaultsToUnavailableAndRejectsEverythingElse")
mutant("in-cluster failure falls back to the offline mode", [(MN, "\t\t\treturn exitRuntime\n\t\t}\n\t\tdefer func() { _ = closer.Close() }()\n\t\thandler = h\n", "\t\t} else {\n\t\t\tdefer func() { _ = closer.Close() }()\n\t\t\thandler = h\n\t\t}\n")], CMD, "TestInClusterModeWithoutConfigurationExits1BeforeBindOrAnnouncement|TestInClusterModeFactoryFailureNeverFallsBackToAnotherMode|TestBinaryInClusterModeWithoutMountedConfigurationExits1AndInvalidModeExits2")
mutant("the in-cluster client is never closed", [(MN, "\t\tdefer func() { _ = closer.Close() }()\n", "\t\t_ = closer\n")], CMD, "TestInClusterModeServesTheIdentityStageThroughTheRealClientAndClosesIt")
mutant("announce the listener before identity construction", [(MN, "\tvar handler http.Handler = gateway.NewHandler()\n", "\tln0, _ := net.Listen(\"tcp\", cfg.Listen)\n\t_, _ = fmt.Fprintf(stdout, \"gateway listening on %s\\n\", ln0.Addr())\n\tvar handler http.Handler = gateway.NewHandler()\n")], CMD, "TestInClusterModeWithoutConfigurationExits1BeforeBindOrAnnouncement")


# A survivor is accepted only with a verified reason that it changes no observable behavior.
REDUNDANT = {
    "do not require a nonempty token file": "client-go reads the token file eagerly while building the transport and rejects an empty or whitespace-only token itself ('read empty token from file'), so the explicit check is defense in depth: with it removed the empty-file and whitespace-file controls still observe ErrClientConfig from NewAPIFromConfig.",
    "allow insecure TLS": "client-go's own HTTPClientFor rejects Insecure together with a root CA file, and the CA-file requirement is checked separately, so removing the Insecure term in validateConfig is defense in depth only (the 'insecure' and 'tls insecure' controls still pass because client-go refuses them).",
}


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def run(argv, cwd, env, log):
    with open(log, "wb") as f:
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            p.wait(timeout=600)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            p.wait()
            return -9, True
    return p.returncode, False


def failing(log):
    names = []
    with open(log, errors="replace") as f:
        for line in f:
            m = re.match(r"\s*--- FAIL: (\w+)", line)
            if m:
                names.append(m.group(1))
    return names


def main(argv):
    repo = out = None
    i = 1
    while i < len(argv):
        if argv[i] == "--repo":
            repo = argv[i + 1]; i += 2
        elif argv[i] == "--out":
            out = argv[i + 1]; i += 2
        else:
            print("unknown argument", argv[i]); return 2
    if not repo or not out:
        print("--repo and --out are required"); return 2
    repo = os.path.abspath(repo)
    os.makedirs(os.path.join(out, "logs"), exist_ok=True)
    os.makedirs(os.path.join(out, "patches"), exist_ok=True)
    env = dict(os.environ)
    env.pop("AGENTPLANE_ENVTEST", None)
    env["GOFLAGS"] = "-mod=readonly"
    env["GOTOOLCHAIN"] = "local"
    before = {f: sha(os.path.join(repo, f)) for f in FILES}
    summary = {"before": [{"path": f, "sha256": h} for f, h in sorted(before.items())], "mutants": [], "baseline": {}}

    def stage():
        tmp = tempfile.mkdtemp(prefix="p2t2-mutation-")
        shutil.copytree(repo, os.path.join(tmp, "w"), ignore=shutil.ignore_patterns(".git", "bin"), symlinks=True)
        return tmp, os.path.join(tmp, "w")

    def full(label):
        tmp, w = stage()
        try:
            code, hung = run(["go", "test", "-count=1", "-race", "./internal/gateway", "./cmd/gateway"], w, env, os.path.join(out, "logs", "baseline-%s.log" % label))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        summary["baseline"][label] = {"exit": code, "hung": hung}
        print("baseline %s: exit %s%s" % (label, code, " HUNG" if hung else ""), flush=True)
        return code == 0 and not hung

    ok = full("before")
    detected = 0
    for n, (name, edits, pkg, runre) in enumerate(M, 1):
        tmp, w = stage()
        rec = {"n": n, "name": name, "package": pkg, "run": runre}
        try:
            patch = ""
            applied = True
            for rel, old, new in edits:
                path = os.path.join(w, rel)
                text = open(path).read()
                if text.count(old) != 1:
                    rec.update(result="NOT APPLICABLE", detail="%s: pattern count %d" % (rel, text.count(old)))
                    applied = False
                    break
                mutated = text.replace(old, new)
                import difflib
                patch += "".join(difflib.unified_diff(text.splitlines(True), mutated.splitlines(True), "a/" + rel, "b/" + rel))
                open(path, "w").write(mutated)
            if applied:
                if "wantedIdentityForMutation" in patch:
                    with open(os.path.join(w, "internal/gateway/zz_mutation_helper.go"), "w") as f:
                        f.write("package gateway\n\nfunc wantedIdentityForMutation() Identity { return Identity{Namespace: \"x\"} }\n")
                with open(os.path.join(out, "patches", "%02d.patch" % n), "w") as f:
                    f.write(patch)
                b = subprocess.run(["go", "vet", pkg], cwd=w, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if b.returncode != 0:
                    rec.update(result="DOES NOT COMPILE", detail=b.stdout.decode(errors="replace")[-300:])
                else:
                    log = os.path.join(out, "logs", "%02d.log" % n)
                    code, hung = run(["go", "test", "-count=1", "-race", "-run", runre, pkg], w, env, log)
                    names = failing(log)
                    hit = code != 0 and bool(names)
                    rec.update(exit=code, hung=hung, failing_tests=sorted(set(names))[:12], result="DETECTED" if hit else ("HUNG" if hung else "SURVIVED"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if rec["result"] == "DETECTED":
            detected += 1
        summary["mutants"].append(rec)
        print("%02d %-9s %s -> %s" % (n, rec["result"], name, ", ".join(rec.get("failing_tests", [])[:2]) or rec.get("detail", "")), flush=True)
    ok = full("after") and ok
    after = {f: sha(os.path.join(repo, f)) for f in FILES}
    summary["after"] = [{"path": f, "sha256": h} for f, h in sorted(after.items())]
    summary["source_hashes_unchanged"] = before == after
    summary["totals"] = {"mutants": len(M), "detected": detected}
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
    for r in summary["mutants"]:
        if r["result"] != "DETECTED" and r["name"] in REDUNDANT:
            r["redundant_reason"] = REDUNDANT[r["name"]]
            print("REDUNDANT (not a control failure): %s -- %s" % (r["name"], REDUNDANT[r["name"]]))
    summary["totals"]["redundant"] = sum(1 for r in summary["mutants"] if "redundant_reason" in r)
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
    bad = [r for r in summary["mutants"] if r["result"] != "DETECTED" and r["name"] not in REDUNDANT]
    print("mutants: %d, detected: %d, not detected or invalid: %d" % (len(M), detected, len(bad)))
    print("source hashes unchanged: %s" % summary["source_hashes_unchanged"])
    return 0 if ok and not bad and summary["source_hashes_unchanged"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
