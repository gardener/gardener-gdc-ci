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

// Package csiimages records which CSI image digests ran in the tested Shoot.
package csiimages

import (
	"context"
	"flag"
	"fmt"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/wait"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/gardener/gardener-gdc-ci/integration/pkg/config"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/config/loader"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/csiimages"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/gardener"
)

var (
	gardenerArtifactsVersion        = flag.String("gardener-artifacts-version", "", "The version string for Gardener artifacts")
	releaseConfigurationFilePath    = flag.String("release-configuration-file-path", "", "the path to the release configuration file")
	continuousConfigurationFilePath = flag.String("continuous-configuration-file-path", "", "the path to the continuous configuration file")
	csiImageDigestsFile             = flag.String("csi-image-digests-file", "", "the file to write the digests of the tested CSI images to")
)

const (
	pollInterval = 15 * time.Second
	pollTimeout  = 5 * time.Minute
)

// TestRecordCSIImageDigests writes the digest of every configured CSI image as it
// runs in the tested Shoot: the CSI controllers in the Shoot's control-plane
// namespace on the Seed, and the CSI node plugin on the Shoot's nodes.
func TestRecordCSIImageDigests(t *testing.T) {
	if *csiImageDigestsFile == "" {
		t.Fatal("--csi-image-digests-file must be set")
	}

	cfg, err := loader.LoadConfig(loader.LoadConfigOptions{
		ReleaseConfigPath:    *releaseConfigurationFilePath,
		ContinuousConfigPath: *continuousConfigurationFilePath,
		GardenerVersion:      *gardenerArtifactsVersion,
	})
	if err != nil {
		t.Fatalf("failed to load configuration: %v", err)
	}
	if cfg.GDCClient != nil {
		defer cfg.GDCClient.Cleanup()
	}
	if cfg.Gardener == nil {
		t.Fatal("the configuration has no gardener section")
	}

	expected, err := csiimages.Expected(cfg.Gardener.CSIImages)
	if err != nil {
		t.Fatalf("invalid CSI image configuration: %v", err)
	}

	ctx := context.Background()
	seedClient, err := newSeedClient(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create seed client: %v", err)
	}
	shootKey := client.ObjectKey{Name: cfg.TestShoot.Name, Namespace: cfg.TestShoot.Namespace}
	shootClients, err := gardener.NewShootClient(ctx, cfg.TestShoot.VirtualGarden.Client, shootKey)
	if err != nil {
		t.Fatalf("failed to create shoot client: %v", err)
	}
	// Namespace of the shoot in the seed is shoot--<project>--<name>
	controlPlaneNamespace := fmt.Sprintf("shoot--%s--%s", cfg.TestShoot.Namespace, cfg.TestShoot.Name)

	var (
		resolved []csiimages.Image
		lastErr  error
		// lastDescription describes the CSI containers that could not be resolved, as
		// it was last logged.
		lastDescription string
	)
	err = wait.PollUntilContextTimeout(ctx, pollInterval, pollTimeout, true, func(ctx context.Context) (bool, error) {
		var pods []corev1.Pod
		for _, source := range []struct {
			client    client.Client
			namespace string
		}{
			{seedClient, controlPlaneNamespace},
			{shootClients.WatchClient, metav1.NamespaceSystem},
		} {
			podList := &corev1.PodList{}
			if lastErr = source.client.List(ctx, podList, client.InNamespace(source.namespace)); lastErr != nil {
				t.Logf("Failed to list pods in namespace %s: %v. Retrying...", source.namespace, lastErr)
				return false, nil
			}
			pods = append(pods, podList.Items...)
		}
		if resolved, lastErr = csiimages.Resolve(expected, pods); lastErr != nil {
			t.Logf("%v. Retrying...", lastErr)
			// Log what the containers look like the first time and whenever it changes.
			if description := csiimages.Describe(expected, pods, controlPlaneNamespace, metav1.NamespaceSystem); description != lastDescription {
				lastDescription = description
				t.Logf("The CSI containers in namespace %s of the Seed and in namespace %s of the Shoot:\n%s",
					controlPlaneNamespace, metav1.NamespaceSystem, description)
			}
			return false, nil
		}
		return true, nil
	})
	if err != nil {
		if lastDescription == "" {
			// The pods could never be listed.
			t.Fatalf("Timeout waiting for the tested CSI images: %v", lastErr)
		}
		t.Fatalf("Timeout waiting for the tested CSI images: %v\nThe CSI containers as last seen:\n%s", lastErr, lastDescription)
	}

	for _, image := range resolved {
		t.Logf("%s: %s:%s@%s", image.Name, image.Repository, image.Tag, image.Digest)
	}
	if err := csiimages.Write(*csiImageDigestsFile, resolved); err != nil {
		t.Fatalf("failed to write %s: %v", *csiImageDigestsFile, err)
	}
	t.Logf("Wrote the digests of %d CSI images to %s", len(resolved), *csiImageDigestsFile)
}

// newSeedClient returns a client for the cluster that hosts the Seed.
func newSeedClient(ctx context.Context, cfg *config.ReleaseTestConfig) (client.Client, error) {
	if cfg.Seed == nil || cfg.Seed.HostCluster == nil {
		return nil, fmt.Errorf("no valid Seed cluster configuration found")
	}
	if cfg.Seed.HostCluster.UserClusterClient != nil {
		return cfg.Seed.HostCluster.UserClusterClient, nil
	}
	hostShoot := cfg.Seed.HostCluster.Shoot
	if hostShoot == nil || hostShoot.VirtualGarden == nil {
		return nil, fmt.Errorf("no valid Seed cluster configuration found")
	}
	hostShootKey := client.ObjectKey{Name: hostShoot.Name, Namespace: hostShoot.Namespace}
	clients, err := gardener.NewShootClient(ctx, hostShoot.VirtualGarden.Client, hostShootKey)
	if err != nil {
		return nil, err
	}
	return clients.WatchClient, nil
}
