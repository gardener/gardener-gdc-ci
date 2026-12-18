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

// describedPod returns a pod on a node. A container whose name starts with "init-" is
// an init container.
func describedPod(namespace, name, node string, phase corev1.PodPhase, containers []corev1.Container, statuses ...corev1.ContainerStatus) corev1.Pod {
	p := corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Namespace: namespace, Name: name},
		Spec:       corev1.PodSpec{NodeName: node},
		Status:     corev1.PodStatus{Phase: phase},
	}
	for _, c := range containers {
		if strings.HasPrefix(c.Name, "init-") {
			p.Spec.InitContainers = append(p.Spec.InitContainers, c)
		} else {
			p.Spec.Containers = append(p.Spec.Containers, c)
		}
	}
	for _, status := range statuses {
		if strings.HasPrefix(status.Name, "init-") {
			p.Status.InitContainerStatuses = append(p.Status.InitContainerStatuses, status)
		} else {
			p.Status.ContainerStatuses = append(p.Status.ContainerStatuses, status)
		}
	}
	return p
}

func container(name, image string) corev1.Container {
	return corev1.Container{Name: name, Image: image}
}

func runningStatus(name, image, imageID string, restarts int32) corev1.ContainerStatus {
	return corev1.ContainerStatus{
		Name: name, Image: image, ImageID: imageID, RestartCount: restarts,
		State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{}},
	}
}

func waitingStatus(name, image, reason string) corev1.ContainerStatus {
	return corev1.ContainerStatus{
		Name: name, Image: image,
		State: corev1.ContainerState{Waiting: &corev1.ContainerStateWaiting{Reason: reason, Message: "must not be printed"}},
	}
}

func TestDescribe(t *testing.T) {
	const (
		seedNamespace = "shoot--garden--test"
		attacher      = registry + "/csi-attacher"
		attacherTag   = attacher + ":v4.8.1-gdcag.8"
		resizer       = registry + "/csi-resizer"
		resizerTag    = resizer + ":v1.13.2-gdcag.7"
		otherAttacher = "gcr.io/anthos-baremetal-release/csi-attacher"
	)
	expected := mustExpected(t, csiConfig())

	// One pod per case; the names sort in this order.
	exact := describedPod(seedNamespace, "csi-a-exact", "node-a", corev1.PodRunning,
		[]corev1.Container{container("csi-attacher", attacherTag)},
		runningStatus("csi-attacher", attacherTag, attacher+"@"+digestA, 0))
	exactLine := seedNamespace + "/csi-a-exact phase=Running node=node-a container=csi-attacher" +
		" image=" + attacherTag + " statusImage=" + attacherTag + " imageID=" + attacher + "@" + digestA +
		" state=running restarts=0"

	withDigest := describedPod(seedNamespace, "csi-b-digest", "node-a", corev1.PodRunning,
		[]corev1.Container{container("csi-attacher", attacherTag+"@"+digestA)},
		runningStatus("csi-attacher", attacherTag+"@"+digestA, attacher+"@"+digestA, 2))
	withDigestLine := seedNamespace + "/csi-b-digest phase=Running node=node-a container=csi-attacher" +
		" image=" + attacherTag + "@" + digestA + " statusImage=" + attacherTag + "@" + digestA +
		" imageID=" + attacher + "@" + digestA + " state=running restarts=2"

	notStarted := describedPod(seedNamespace, "csi-c-waiting", "node-b", corev1.PodPending,
		[]corev1.Container{container("csi-resizer", resizerTag)},
		waitingStatus("csi-resizer", resizerTag, "ImagePullBackOff"))
	notStartedLine := seedNamespace + "/csi-c-waiting phase=Pending node=node-b container=csi-resizer" +
		" image=" + resizerTag + " statusImage=" + resizerTag + " imageID=<none> state=waiting(ImagePullBackOff) restarts=0"

	otherPath := describedPod(metav1.NamespaceSystem, "csi-d-other-path", "node-c", corev1.PodRunning,
		[]corev1.Container{container("attacher", otherAttacher+":v4.8.1-gke.45")},
		runningStatus("attacher", otherAttacher+":v4.8.1-gke.45", otherAttacher+"@"+digestB, 0))
	otherPathLine := "kube-system/csi-d-other-path phase=Running node=node-c container=attacher" +
		" image=" + otherAttacher + ":v4.8.1-gke.45 statusImage=" + otherAttacher + ":v4.8.1-gke.45" +
		" imageID=" + otherAttacher + "@" + digestB + " state=running restarts=0"

	// A pod that is not scheduled yet: no node, no phase, no container statuses. Its
	// other containers are described too, the init container first.
	unscheduled := describedPod(metav1.NamespaceSystem, "csi-e-unscheduled", "", "",
		[]corev1.Container{
			container("sidecar", "registry.k8s.io/pause:3.10"),
			container("csi-resizer", resizerTag),
			container("init-permissions", "registry.k8s.io/busybox:1.37"),
		})
	unscheduledLines := "kube-system/csi-e-unscheduled phase=<none> node=<none> init-container=init-permissions" +
		" image=registry.k8s.io/busybox:1.37 statusImage=<none> imageID=<none> state=<none> restarts=<none>\n" +
		"kube-system/csi-e-unscheduled phase=<none> node=<none> container=csi-resizer" +
		" image=" + resizerTag + " statusImage=<none> imageID=<none> state=<none> restarts=<none>\n" +
		"kube-system/csi-e-unscheduled phase=<none> node=<none> container=sidecar" +
		" image=registry.k8s.io/pause:3.10 statusImage=<none> imageID=<none> state=<none> restarts=<none>"

	unrelated := describedPod(seedNamespace, "kube-apiserver-0", "node-a", corev1.PodRunning,
		[]corev1.Container{container("kube-apiserver", "registry.k8s.io/kube-apiserver:v1.35.0")},
		runningStatus("kube-apiserver", "registry.k8s.io/kube-apiserver:v1.35.0", "registry.k8s.io/kube-apiserver@"+digestB, 0))

	for name, tc := range map[string]struct {
		pod  corev1.Pod
		want string
	}{
		"a container with the exact image and an image ID":      {exact, exactLine},
		"a spec image that carries a digest":                    {withDigest, withDigestLine},
		"why a container without an image ID waits":             {notStarted, notStartedLine},
		"the same image under another repository path":          {otherPath, otherPathLine},
		"the other containers of a pod and a pod without state": {unscheduled, unscheduledLines},
	} {
		t.Run("shows "+name, func(t *testing.T) {
			if got := Describe(expected, []corev1.Pod{unrelated, tc.pod}); got != tc.want {
				t.Errorf("Describe() =\n%s\nwant\n%s", got, tc.want)
			}
		})
	}

	t.Run("shows a terminated container whose image ID alone names a CSI image", func(t *testing.T) {
		p := describedPod(seedNamespace, "retagged", "node-a", corev1.PodFailed,
			[]corev1.Container{container("main", "localhost:5000/mirror:latest")},
			corev1.ContainerStatus{
				Name: "main", Image: "localhost:5000/mirror:latest", ImageID: "docker-pullable://" + resizer + "@" + digestA, RestartCount: 7,
				State: corev1.ContainerState{Terminated: &corev1.ContainerStateTerminated{Reason: "OOMKilled", Message: "must not be printed"}},
			})
		want := seedNamespace + "/retagged phase=Failed node=node-a container=main image=localhost:5000/mirror:latest" +
			" statusImage=localhost:5000/mirror:latest imageID=docker-pullable://" + resizer + "@" + digestA +
			" state=terminated(OOMKilled) restarts=7"
		if got := Describe(expected, []corev1.Pod{p}); got != want {
			t.Errorf("Describe() =\n%s\nwant\n%s", got, want)
		}
	})

	t.Run("counts the pods per namespace when no container is relevant", func(t *testing.T) {
		const none = "no container refers to the repository of an expected CSI image; pods per namespace: "
		other := unrelated
		other.Name = "kube-scheduler-0"
		// A local image ID and a registry with a port name no CSI repository.
		local := describedPod(metav1.NamespaceSystem, "local", "node-a", corev1.PodRunning,
			[]corev1.Container{container("main", "localhost:5000/csi-attacher-proxy:csi-attacher")},
			runningStatus("main", "sha256:1234", digestA, 0))
		for name, tc := range map[string]struct {
			pods       []corev1.Pod
			namespaces []string
			want       string
		}{
			"the namespaces of the pods":       {[]corev1.Pod{unrelated, local, other}, nil, "kube-system=1, shoot--garden--test=2"},
			"a listed namespace without pods":  {[]corev1.Pod{local}, []string{seedNamespace, metav1.NamespaceSystem}, "kube-system=1, shoot--garden--test=0"},
			"no pods in the listed namespaces": {nil, []string{seedNamespace, metav1.NamespaceSystem}, "kube-system=0, shoot--garden--test=0"},
			"no pods at all":                   {nil, nil, "<none>"},
		} {
			t.Run(name, func(t *testing.T) {
				if got := Describe(expected, tc.pods, tc.namespaces...); got != none+tc.want {
					t.Errorf("Describe() = %q, want %q", got, none+tc.want)
				}
			})
		}
	})

	t.Run("is sorted and does not depend on the order of the pods", func(t *testing.T) {
		want := strings.Join([]string{otherPathLine, unscheduledLines, exactLine, withDigestLine, notStartedLine}, "\n")
		pods := []corev1.Pod{exact, withDigest, notStarted, otherPath, unscheduled, unrelated}
		reversed := make([]corev1.Pod, 0, len(pods))
		for i := len(pods) - 1; i >= 0; i-- {
			reversed = append(reversed, pods[i])
		}
		for _, order := range [][]corev1.Pod{pods, reversed} {
			for rotation := range order {
				rotated := append(append([]corev1.Pod{}, order[rotation:]...), order[:rotation]...)
				if got := Describe(expected, rotated, seedNamespace, metav1.NamespaceSystem); got != want {
					t.Fatalf("Describe() =\n%s\nwant\n%s", got, want)
				}
			}
		}
	})

	t.Run("prints nothing but the described fields", func(t *testing.T) {
		const secret = "must-not-be-printed"
		p := exact.DeepCopy()
		p.Annotations = map[string]string{"note": secret}
		p.Labels = map[string]string{"label": secret}
		p.Spec.ServiceAccountName = secret
		p.Spec.Containers[0].Command = []string{secret}
		p.Spec.Containers[0].Args = []string{"--token=" + secret}
		p.Spec.Containers[0].Env = []corev1.EnvVar{{Name: "TOKEN", Value: secret}}
		p.Status.Message = secret
		p.Status.ContainerStatuses[0].ContainerID = "containerd://" + secret
		p.Status.ContainerStatuses[0].LastTerminationState.Terminated = &corev1.ContainerStateTerminated{Reason: "Error", Message: secret}
		if got := Describe(expected, []corev1.Pod{*p}); got != exactLine {
			t.Errorf("Describe() =\n%s\nwant\n%s", got, exactLine)
		}
	})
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
