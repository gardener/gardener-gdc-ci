// Copyright 2025 Google LLC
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

package release

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	gardencorev1beta1 "github.com/gardener/gardener/pkg/apis/core/v1beta1"
	gardenv1beta1constants "github.com/gardener/gardener/pkg/apis/core/v1beta1/constants"
	"gopkg.in/yaml.v2"

	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/gardener/gardener-gdc-ci/integration/pkg/config"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/gdcloud"
)

// LoadOptions contains configuration options for loading the release test config.
type LoadOptions struct {
	AllocateNewClusters         bool
	OnlyGarden                  bool
	AllowMissingGarden          bool
	LocalGDCloudSessionFallback bool
	SkipImagePullCredentials    bool
}

// Option is a function that configures LoadOptions.
type Option func(*LoadOptions)

// WithClusterAllocation returns an Option that enables the allocation of new clusters.
func WithClusterAllocation() Option {
	return func(o *LoadOptions) {
		o.AllocateNewClusters = true
	}
}

// WithOnlyGarden returns an Option that skips seed/shoot matching for garden-only provisioning.
func WithOnlyGarden() Option {
	return func(o *LoadOptions) {
		o.OnlyGarden = true
	}
}

// WithAllowMissingGarden returns an Option that allows loading the config even if no Garden cluster is found.
func WithAllowMissingGarden() Option {
	return func(o *LoadOptions) {
		o.AllowMissingGarden = true
	}
}

// WithLocalGDCloudSessionFallback returns an Option that allows initializing gdcloud from the
// developer's local gdcloud CLI session (~/.config/gdcloud) when service account credentials are not set.
func WithLocalGDCloudSessionFallback() Option {
	return func(o *LoadOptions) {
		o.LocalGDCloudSessionFallback = true
	}
}

// WithSkipImagePullCredentials returns an Option that skips loading Harbor imagePullSecret credentials
// for suites (such as teardown) that do not deploy workloads.
func WithSkipImagePullCredentials() Option {
	return func(o *LoadOptions) {
		o.SkipImagePullCredentials = true
	}
}

// optionsKey is the key used to store LoadOptions in context.Context.
type optionsKey struct{}

// LoadReleaseTestConfig orchestrates the loading and processing of the integration test configuration.
// It performs the following steps:
// 1. Reads and unmarshals the pipeline configuration from the provided YAML file.
// 2. Initializes the GDC environment by fetching CA data (if necessary) and calling gdcloudInit.
// 3. Selects a Garden cluster to be used for the test run.
// 4. Selects a Shoot cluster to be used as a Seed, including its network configuration.
// 5. Creates a global API client.
// 6. Fetches harbor pull credentials.
// Finally, it assembles and returns a fully initialized ReleaseTestConfig struct.
func LoadReleaseTestConfig(releaseConfigurationFilePath, gardenerArtifactsVersion string, opts ...Option) (*config.ReleaseTestConfig, error) {
	options := &LoadOptions{}
	for _, o := range opts {
		o(options)
	}

	ctx := context.WithValue(context.Background(), optionsKey{}, options)

	pipelineCfg, err := loadPipelineConfig(releaseConfigurationFilePath)
	if err != nil {
		return nil, err
	}

	if len(pipelineCfg.GDC.VirtualGardenUserClusters) == 0 {
		return nil, fmt.Errorf("gdc.virtualGardenUserClusters must be configured")
	}
	if !options.OnlyGarden && len(pipelineCfg.GDC.SoilPoolUserClusters) == 0 {
		return nil, fmt.Errorf("gdc.soilPoolUserClusters must be configured")
	}

	gdcClient, err := prepareGDC(ctx, pipelineCfg)
	if err != nil {
		return nil, err
	}

	virtualGardenConfig, runtimeClient, runtimeClusterName, gardenCandidate, gardenNeedsAnnotation, err := findGardenClusterFromGDCUserClustersPool(ctx, pipelineCfg.GDC.VirtualGardenUserClusters, gardenerArtifactsVersion, gdcClient)
	if err != nil {
		return nil, fmt.Errorf("failed to get matching garden cluster: %w", err)
	}

	var seedConfig *config.SeedConfig
	if !options.OnlyGarden {
		var shootCandidate *gardencorev1beta1.Shoot
		var shootGardenClient client.WithWatch
		var shootNeedsAnnotation bool
		seedConfig, shootCandidate, shootGardenClient, shootNeedsAnnotation, err = findShootClusterToHostSeed(ctx, pipelineCfg.GDC.SoilPoolUserClusters, gardenerArtifactsVersion, gdcClient)
		if err != nil {
			return nil, fmt.Errorf("failed to find matching seed cluster: %w", err)
		} else if shootNeedsAnnotation {
			if err := annotateResource(ctx, shootGardenClient, shootCandidate, "shoot", gardenerArtifactsVersion); err != nil {
				return nil, err
			}
		}
	}

	// Proceed to annotate garden if necessary
	if gardenNeedsAnnotation && gardenCandidate != nil {
		if err := annotateResource(ctx, runtimeClient, gardenCandidate, "garden cluster", gardenerArtifactsVersion); err != nil {
			return nil, err
		}
	}

	globalClient, err := config.GetGlobalClient(gdcClient)
	if err != nil {
		return nil, fmt.Errorf("failed to get global client: %w", err)
	}

	managementClients := make(map[string]client.WithWatch)
	for _, zone := range pipelineCfg.GDC.Zones {
		c, err := config.GetManagementClient(gdcClient, pipelineCfg.GDC.Org, zone)
		if err != nil {
			return nil, fmt.Errorf("failed to get management client for zone %s: %w", zone, err)
		}
		managementClients[zone] = c
	}

	var pullCredentials []byte
	if !options.SkipImagePullCredentials {
		pullCredentials, err = config.AccessLatestSecret(ctx, "harbor-docker-config")
		if err != nil && !errors.Is(err, config.ErrOptionalSecretNotConfigured) {
			return nil, fmt.Errorf("failed to fetch harbor docker config secret: %w", err)
		}
	}

	releaseTestConfig := &config.ReleaseTestConfig{
		GDCClient: gdcClient,
		TestShoot: &config.ShootConfig{
			Name:          fmt.Sprintf("sh-%s", GetCommitHashOrSanitize(gardenerArtifactsVersion)),
			Namespace:     gardenv1beta1constants.GardenNamespace,
			VirtualGarden: virtualGardenConfig,
		},
		Seed:                    seedConfig,
		RuntimeClusterClient:    runtimeClient,
		RuntimeClusterClientSet: buildClientsetForRuntimeCluster(runtimeClusterName),
		RuntimeClusterName:      runtimeClusterName,
		ImagePullCredentials:    pullCredentials,
		GlobalAPIClient:         globalClient,
		ManagementClients:       managementClients,
		GDC:                     &pipelineCfg.GDC,
		Gardener:                &pipelineCfg.Gardener,
	}

	return releaseTestConfig, nil
}

// loadPipelineConfig reads a YAML file from the given path and unmarshals it
// into a pipelineConfig struct.
func loadPipelineConfig(releaseConfigurationFilePath string) (*pipelineConfig, error) {
	yamlFile, err := os.ReadFile(filepath.Clean(releaseConfigurationFilePath)) // #nosec G304 -- trusted pipeline configuration path
	if err != nil {
		return nil, fmt.Errorf("failed to read YAML file at %s: %w", releaseConfigurationFilePath, err)
	}

	pipelineCfg := &pipelineConfig{}
	if err := yaml.Unmarshal(yamlFile, pipelineCfg); err != nil {
		return nil, fmt.Errorf("failed to unmarshal YAML content: %w", err)
	}
	return pipelineCfg, nil
}

// prepareGDC ensures the GDC environment is ready. It fetches the GDC CA data if it's
// not already present in the configuration and then initializes the gdcloud environment.
func prepareGDC(ctx context.Context, pipelineCfg *pipelineConfig) (*gdcloud.TestingClient, error) {
	if pipelineCfg.GDC.CAData == "" {
		caData, err := config.FetchGDCCAData(pipelineCfg.GDC.ConsoleURL)
		if err != nil {
			return nil, fmt.Errorf("failed to fetch CA data: %w", err)
		}
		pipelineCfg.GDC.CAData = caData
	}

	gdcClient, err := gdcloudInit(ctx, pipelineCfg)
	if err != nil {
		return nil, fmt.Errorf("failed to initialize gdcloud: %w", err)
	}
	return gdcClient, nil
}
