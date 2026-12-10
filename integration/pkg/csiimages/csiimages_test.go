// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package csiimages

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"

	"github.com/gardener/gardener-gdc-ci/integration/pkg/config"
)

const (
	registry = "harbor.org.internal/library/private-cloud-staging"
	digestA  = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	digestB  = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
)

func csiConfig() *config.CSIImagesConfig {
	return &config.CSIImagesConfig{
		CSIDriver:              &config.ImageConfig{Repository: registry + "/kvcsi-driver-gdch", Tag: "v0.0.0-gke.45"},
		CSIProvisioner:         &config.ImageConfig{Repository: registry + "/csi-provisioner", Tag: "v6.0.1-gdcag.9"},
		CSIAttacher:            &config.ImageConfig{Repository: registry + "/csi-attacher", Tag: "v4.8.1-gdcag.8"},
		CSIResizer:             &config.ImageConfig{Repository: registry + "/csi-resizer", Tag: "v1.13.2-gdcag.7"},
		CSISnapshotter:         &config.ImageConfig{Repository: registry + "/csi-snapshotter", Tag: "v8.2.1-gdcag.10"},
		CSISnapshotController:  &config.ImageConfig{Repository: registry + "/snapshot-controller", Tag: "v8.5.0-gke.30"},
		CSILivenessProbe:       &config.ImageConfig{Repository: registry + "/livenessprobe", Tag: "v2.9.0-gke.1"},
		CSINodeDriverRegistrar: &config.ImageConfig{Repository: registry + "/csi-node-driver-registrar", Tag: "v2.13.0-gke.21"},
	}
}

// pod returns a pod whose containers run the given images. Each value is
// "<image>|<imageID>".
func pod(namespace, name string, containers map[string]string) corev1.Pod {
	p := corev1.Pod{ObjectMeta: metav1.ObjectMeta{Namespace: namespace, Name: name}}
	for containerName, value := range containers {
		image, imageID, _ := strings.Cut(value, "|")
		p.Spec.Containers = append(p.Spec.Containers, corev1.Container{Name: containerName, Image: image})
		p.Status.ContainerStatuses = append(p.Status.ContainerStatuses, corev1.ContainerStatus{Name: containerName, ImageID: imageID})
	}
	return p
}

// testedPods returns the CSI pods of a healthy Shoot: the controllers in the Seed
// and the node plugin on two Shoot nodes.
func testedPods() []corev1.Pod {
	run := func(image, tag, digest string) string {
		return registry + "/" + image + ":" + tag + "|" + registry + "/" + image + "@" + digest
	}
	node := map[string]string{
		"csi-driver":                run("kvcsi-driver-gdch", "v0.0.0-gke.45", digestA),
		"csi-node-driver-registrar": run("csi-node-driver-registrar", "v2.13.0-gke.21", digestA),
		"csi-liveness-probe":        run("livenessprobe", "v2.9.0-gke.1", digestA),
	}
	return []corev1.Pod{
		pod("shoot--garden--test", "csi-driver-controller-0", map[string]string{
			"csi-driver":         run("kvcsi-driver-gdch", "v0.0.0-gke.45", digestA),
			"csi-provisioner":    run("csi-provisioner", "v6.0.1-gdcag.9", digestA),
			"csi-attacher":       run("csi-attacher", "v4.8.1-gdcag.8", digestA),
			"csi-resizer":        run("csi-resizer", "v1.13.2-gdcag.7", digestA),
			"csi-snapshotter":    run("csi-snapshotter", "v8.2.1-gdcag.10", digestA),
			"csi-liveness-probe": run("livenessprobe", "v2.9.0-gke.1", digestA),
		}),
		pod("shoot--garden--test", "csi-snapshot-controller-0", map[string]string{
			"csi-snapshot-controller": run("snapshot-controller", "v8.5.0-gke.30", digestA),
		}),
		pod("shoot--garden--test", "kube-apiserver-0", map[string]string{
			"kube-apiserver": "registry.k8s.io/kube-apiserver:v1.35.0|registry.k8s.io/kube-apiserver@" + digestB,
		}),
		pod("kube-system", "csi-driver-node-a", node),
		pod("kube-system", "csi-driver-node-b", node),
	}
}

func mustExpected(t *testing.T, cfg *config.CSIImagesConfig) []Image {
	t.Helper()
	expected, err := Expected(cfg)
	if err != nil {
		t.Fatalf("Expected() failed: %v", err)
	}
	return expected
}

func TestExpected(t *testing.T) {
	t.Run("returns the eight image vector names", func(t *testing.T) {
		expected := mustExpected(t, csiConfig())
		var names []string
		for _, image := range expected {
			names = append(names, image.Name)
		}
		want := "csi-driver csi-provisioner csi-attacher csi-resizer csi-snapshotter csi-snapshot-controller csi-liveness-probe csi-node-driver-registrar"
		if got := strings.Join(names, " "); got != want {
			t.Errorf("names = %q, want %q", got, want)
		}
		if expected[0].Repository != registry+"/kvcsi-driver-gdch" || expected[0].Tag != "v0.0.0-gke.45" || expected[0].Digest != "" {
			t.Errorf("unexpected csi-driver: %+v", expected[0])
		}
	})

	t.Run("splits a configured digest from the tag", func(t *testing.T) {
		cfg := csiConfig()
		cfg.CSIDriver.Tag = "v0.0.0-gke.45@" + digestA
		expected := mustExpected(t, cfg)
		if expected[0].Tag != "v0.0.0-gke.45" || expected[0].Digest != digestA {
			t.Errorf("unexpected csi-driver: %+v", expected[0])
		}
	})

	for name, mutate := range map[string]func(*config.CSIImagesConfig){
		"missing image":  func(c *config.CSIImagesConfig) { c.CSIResizer = nil },
		"missing tag":    func(c *config.CSIImagesConfig) { c.CSIResizer.Tag = "" },
		"digest only":    func(c *config.CSIImagesConfig) { c.CSIResizer.Tag = "@" + digestA },
		"invalid digest": func(c *config.CSIImagesConfig) { c.CSIResizer.Tag = "v1.13.2-gdcag.7@sha256:1234" },
	} {
		t.Run("rejects "+name, func(t *testing.T) {
			cfg := csiConfig()
			mutate(cfg)
			if _, err := Expected(cfg); err == nil || !strings.Contains(err.Error(), "csi-resizer") {
				t.Errorf("Expected() error = %v, want an error naming csi-resizer", err)
			}
		})
	}

	if _, err := Expected(nil); err == nil {
		t.Error("Expected(nil) must fail")
	}
}

func TestResolve(t *testing.T) {
	t.Run("returns the digest every tested CSI image runs with", func(t *testing.T) {
		resolved, err := Resolve(mustExpected(t, csiConfig()), testedPods())
		if err != nil {
			t.Fatalf("Resolve() failed: %v", err)
		}
		if len(resolved) != 8 {
			t.Fatalf("got %d images, want 8", len(resolved))
		}
		for _, image := range resolved {
			if image.Digest != digestA {
				t.Errorf("%s digest = %q, want %q", image.Name, image.Digest, digestA)
			}
		}
	})

	t.Run("ignores an image ID that names another repository", func(t *testing.T) {
		// A node that already holds the liveness probe under another name reports that
		// name with another digest. The digest of the configured repository wins.
		pods := testedPods()
		for i, status := range pods[4].Status.ContainerStatuses {
			if status.Name == "csi-liveness-probe" {
				pods[4].Status.ContainerStatuses[i].ImageID = "gcr.io/private-cloud-staging/livenessprobe@" + digestB
			}
		}
		resolved, err := Resolve(mustExpected(t, csiConfig()), pods)
		if err != nil {
			t.Fatalf("Resolve() failed: %v", err)
		}
		for _, image := range resolved {
			if image.Digest != digestA {
				t.Errorf("%s digest = %q, want %q", image.Name, image.Digest, digestA)
			}
		}
	})

	t.Run("accepts a matching configured digest", func(t *testing.T) {
		cfg := csiConfig()
		cfg.CSISnapshotController.Tag += "@" + digestA
		pods := testedPods()
		pods[1].Spec.Containers[0].Image += "@" + digestA
		if _, err := Resolve(mustExpected(t, cfg), pods); err != nil {
			t.Errorf("Resolve() failed: %v", err)
		}
	})

	for name, tc := range map[string]struct {
		mutate  func(cfg *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod
		wantErr string
	}{
		"an image that runs nowhere": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				return append(pods[:1], pods[2:]...)
			},
			wantErr: "csi-snapshot-controller: no running container uses",
		},
		"a container that has not started": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				pods[1].Status.ContainerStatuses[0].ImageID = ""
				return pods
			},
			wantErr: "csi-snapshot-controller: no running container uses",
		},
		"another tag than the configured one": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				pods[1].Spec.Containers[0].Image = registry + "/snapshot-controller:v8.7.0-gke.3"
				return pods
			},
			wantErr: "csi-snapshot-controller: no running container uses",
		},
		"different digests on two nodes": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				for i, status := range pods[4].Status.ContainerStatuses {
					if status.Name == "csi-node-driver-registrar" {
						pods[4].Status.ContainerStatuses[i].ImageID = registry + "/csi-node-driver-registrar@" + digestB
					}
				}
				return pods
			},
			wantErr: "csi-node-driver-registrar: runs with",
		},
		"a digest other than the configured one": {
			mutate: func(cfg *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				cfg.CSISnapshotController.Tag += "@" + digestB
				pods[1].Spec.Containers[0].Image += "@" + digestB
				return pods
			},
			wantErr: "csi-snapshot-controller: configured digest " + digestB,
		},
		"an image that only reports another repository": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				pods[1].Status.ContainerStatuses[0].ImageID = "gcr.io/anthos-baremetal-release/snapshot-controller@" + digestA
				return pods
			},
			wantErr: "csi-snapshot-controller: no running container reports a digest of " + registry + "/snapshot-controller",
		},
		"a local image ID": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				pods[1].Status.ContainerStatuses[0].ImageID = digestA
				return pods
			},
			wantErr: "is not a repository digest",
		},
		"a malformed digest": {
			mutate: func(_ *config.CSIImagesConfig, pods []corev1.Pod) []corev1.Pod {
				pods[1].Status.ContainerStatuses[0].ImageID = registry + "/snapshot-controller@sha256:1234"
				return pods
			},
			wantErr: "has an invalid digest",
		},
	} {
		t.Run("rejects "+name, func(t *testing.T) {
			cfg := csiConfig()
			pods := tc.mutate(cfg, testedPods())
			resolved, err := Resolve(mustExpected(t, cfg), pods)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("Resolve() error = %v, want an error containing %q", err, tc.wantErr)
			}
			if resolved != nil {
				t.Errorf("Resolve() returned images together with an error: %+v", resolved)
			}
		})
	}
}

func TestWrite(t *testing.T) {
	path := filepath.Join(t.TempDir(), "csi-image-digests.json")
	images := []Image{{Name: "csi-driver", Repository: registry + "/kvcsi-driver-gdch", Tag: "v0.0.0-gke.45", Digest: digestA}}
	if err := Write(path, images); err != nil {
		t.Fatalf("Write() failed: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("cannot read %s: %v", path, err)
	}
	var report Report
	if err := json.Unmarshal(data, &report); err != nil {
		t.Fatalf("%s is not valid JSON: %v", path, err)
	}
	if len(report.Images) != 1 || report.Images[0] != images[0] {
		t.Errorf("report = %+v, want %+v", report.Images, images)
	}
}
