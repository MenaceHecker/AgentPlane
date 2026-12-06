package kindshape

import (
	"os"
	"reflect"
	"testing"

	"sigs.k8s.io/yaml"
)

const netpolConfigPath = "../../deploy/kind/netpol-config.yaml"

type kindConfigForTest struct {
	Kind       string `json:"kind"`
	APIVersion string `json:"apiVersion"`
	Networking struct {
		DisableDefaultCNI bool   `json:"disableDefaultCNI"`
		PodSubnet         string `json:"podSubnet"`
		ServiceSubnet     string `json:"serviceSubnet"`
	} `json:"networking"`
	Nodes []nodeConfig `json:"nodes"`
}

func readKindConfig(t *testing.T, path string) kindConfigForTest {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var cfg kindConfigForTest
	if err := yaml.UnmarshalStrict(data, &cfg); err != nil {
		t.Fatalf("invalid kind config %s: %v", path, err)
	}
	return cfg
}

func TestNetpolConfigPreservesTopologyAndDisablesDefaultCNI(t *testing.T) {
	base := readKindConfig(t, configPath)
	netpol := readKindConfig(t, netpolConfigPath)
	if netpol.Kind != "Cluster" || netpol.APIVersion != "kind.x-k8s.io/v1alpha4" {
		t.Fatalf("kind config identity = %s %s", netpol.APIVersion, netpol.Kind)
	}
	if !netpol.Networking.DisableDefaultCNI {
		t.Fatal("P1-T8 config must disable kindnet before Cilium installation")
	}
	if netpol.Networking.PodSubnet != "10.244.0.0/16" {
		t.Fatalf("pod subnet = %q, want 10.244.0.0/16", netpol.Networking.PodSubnet)
	}
	if netpol.Networking.ServiceSubnet != "" {
		t.Fatalf("service subnet = %q; preserve kind's existing default", netpol.Networking.ServiceSubnet)
	}
	if !reflect.DeepEqual(netpol.Nodes, base.Nodes) {
		t.Fatalf("P1-T8 nodes differ from the approved topology:\n got: %#v\nwant: %#v", netpol.Nodes, base.Nodes)
	}
}
