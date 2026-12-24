//go:build ignore

// gen_save writes a `docker save` archive with the REAL Moby v28.0.4 exporter (image/tarexport), real image and
// reference stores, and layers served from plain tar files. It is an offline fixture generator: no daemon, no registry,
// no container. It is not part of any AgentPlane build and never runs in tests; see ../exporter-profile/provenance.json
// for the exact source, toolchain and command.
//
//	gen_save CONFIG.json OUT.tar NAME LAYER0.tar [LAYER1.tar ...]
//
// NAME is a tag, or repository[:tag]@sha256:... for an image known only by digest, as a pulled pinned image is.
package main

import (
	"bytes"
	"context"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/distribution/reference"
	"github.com/docker/docker/api/types/events"
	"github.com/docker/docker/image"
	"github.com/docker/docker/image/tarexport"
	"github.com/docker/docker/layer"
	refstore "github.com/docker/docker/reference"
	"github.com/opencontainers/go-digest"
)

type fileLayer struct {
	layer.Layer // the exporter uses only the methods below; anything else panics
	chain       layer.ChainID
	diff        layer.DiffID
	data        []byte
}

func (l *fileLayer) ChainID() layer.ChainID { return l.chain }
func (l *fileLayer) DiffID() layer.DiffID   { return l.diff }
func (l *fileLayer) TarStream() (io.ReadCloser, error) {
	return io.NopCloser(bytes.NewReader(l.data)), nil
}

type layers struct {
	layer.Store
	byChain map[layer.ChainID]*fileLayer
}

func (s *layers) Get(id layer.ChainID) (layer.Layer, error) {
	if l, ok := s.byChain[id]; ok {
		return l, nil
	}
	return nil, layer.ErrLayerDoesNotExist
}

func (s *layers) Release(layer.Layer) ([]layer.Metadata, error) { return nil, nil }

type quiet struct{}

func (quiet) LogImageEvent(context.Context, string, string, events.Action) {}

func must(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	config, err := os.ReadFile(os.Args[1])
	must(err)
	work, err := os.MkdirTemp("", "gen-save-")
	must(err)
	defer os.RemoveAll(work)

	store := &layers{byChain: map[layer.ChainID]*fileLayer{}}
	var diffs []layer.DiffID
	for _, path := range os.Args[4:] {
		data, err := os.ReadFile(path)
		must(err)
		diff := layer.DiffID(digest.FromBytes(data))
		diffs = append(diffs, diff)
		chain := layer.CreateChainID(diffs)
		store.byChain[chain] = &fileLayer{chain: chain, diff: diff, data: data}
	}

	backend, err := image.NewFSStoreBackend(filepath.Join(work, "imagedb"))
	must(err)
	images, err := image.NewImageStore(backend, store)
	must(err)
	id, err := images.Create(config)
	must(err)
	refs, err := refstore.NewReferenceStore(filepath.Join(work, "repositories.json"))
	must(err)
	named, err := reference.ParseNormalizedNamed(os.Args[3])
	must(err)
	if strings.Contains(os.Args[3], "@") {
		canonical, ok := named.(reference.Canonical)
		if !ok {
			panic("not a canonical reference")
		}
		// the store holds a pulled digest without the tag
		canonical, err = reference.WithDigest(reference.TrimNamed(canonical), canonical.Digest())
		must(err)
		must(refs.AddDigest(canonical, id.Digest(), true))
	} else {
		must(refs.AddTag(named, id.Digest(), true))
	}

	out, err := os.Create(os.Args[2])
	must(err)
	defer out.Close()
	must(tarexport.NewTarExporter(images, store, refs, quiet{}, nil).Save(context.Background(), []string{os.Args[3]}, out))
}
