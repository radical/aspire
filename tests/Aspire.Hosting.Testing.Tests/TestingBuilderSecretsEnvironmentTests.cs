// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Reflection;
using Aspire.Hosting.Dcp;
using Microsoft.Extensions.Configuration.UserSecrets;
using Microsoft.Extensions.DependencyInjection;
using Xunit;

namespace Aspire.Hosting.Testing.Tests;

[Collection(AppHostSecretsEnvironmentCollection.Name)]
public class TestingBuilderSecretsEnvironmentTests
{
    [Fact]
    public void SelectingRunRejectsAPublishOperationFromTheEnvironment()
    {
        const string operationKey = "AppHost__Operation";
        var configuredOperation = Environment.GetEnvironmentVariable(operationKey);
        try
        {
            Environment.SetEnvironmentVariable(operationKey, "publish");

            var exception = Assert.Throws<InvalidOperationException>(() =>
                DistributedApplicationTestingBuilder.Create(new() { Operation = DistributedApplicationOperation.Run }, []));

            Assert.Contains("requested operation 'run'", exception.Message);
            Assert.Contains("specifies 'publish'", exception.Message);
        }
        finally
        {
            Environment.SetEnvironmentVariable(operationKey, configuredOperation);
        }
    }

    [Fact]
    public async Task IsolatingStateExcludesAssemblyUserSecretValuesAndLeavesTheFileUnchanged()
    {
        const string appDataKey = "APPDATA";
        const string contents = """{"Parameters:assemblySecret":"developer"}""";
        var previousAppData = Environment.GetEnvironmentVariable(appDataKey);
        var directory = Directory.CreateTempSubdirectory();
        try
        {
            Environment.SetEnvironmentVariable(appDataKey, directory.FullName);
            var assembly = typeof(Projects.TestingAppHost1_SecretsAppHost).Assembly;
            var id = assembly.GetCustomAttribute<UserSecretsIdAttribute>()!.UserSecretsId;
            var secrets = PathHelper.GetSecretsPathFromSecretsId(id);
            Directory.CreateDirectory(Path.GetDirectoryName(secrets)!);
            File.WriteAllText(secrets, contents);
            await using var builder = await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_SecretsAppHost>(
                new() { IsolateAppHostState = true }, ["--environment=Development"]);

            Assert.Equal(assembly.GetName().Name, builder.Environment.ApplicationName);
            Assert.Null(builder.Configuration["Parameters:assemblySecret"]);
            Assert.True(builder.UserSecretsManager.TrySetSecret("Parameters:assemblySecret", "isolated"));
            Assert.Equal(contents, File.ReadAllText(secrets));
        }
        finally
        {
            Environment.SetEnvironmentVariable(appDataKey, previousAppData);
            directory.Delete(recursive: true);
        }
    }

    [Theory]
    [InlineData("""{"Parameters:legacy":"developer"}""")]
    [InlineData("{ malformed secrets")]
    public async Task IsolatingStateIgnoresAmbientLegacyAndAspireSecrets(string legacyContents)
    {
        const string appDataKey = "APPDATA";
        const string secretsFileKey = "ASPIRE_SECRETS_FILE";
        const string secretsIdKey = "ASPIRE_USER_SECRETS_ID";
        const string originalAspireFile = """{"Parameters:developer":"original"}""";
        var appData = Environment.GetEnvironmentVariable(appDataKey);
        var ambientSecretsFile = Environment.GetEnvironmentVariable(secretsFileKey);
        var ambientSecretsId = Environment.GetEnvironmentVariable(secretsIdKey);
        var directory = Directory.CreateTempSubdirectory();
        try
        {
            var developerFile = Path.Combine(directory.FullName, "developer.json");
            Environment.SetEnvironmentVariable(appDataKey, directory.FullName);
            Environment.SetEnvironmentVariable(secretsFileKey, developerFile);
            var userSecretsId = $"aspire-isolation-{Guid.NewGuid():N}";
            Environment.SetEnvironmentVariable(secretsIdKey, userSecretsId);
            var legacyFile = PathHelper.GetSecretsPathFromSecretsId(userSecretsId);
            Directory.CreateDirectory(Path.GetDirectoryName(legacyFile)!);
            File.WriteAllText(legacyFile, legacyContents);
            File.WriteAllText(developerFile, originalAspireFile);

            await using var builder = await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(
                new() { IsolateAppHostState = true }, ["--environment=Development"]);

            Assert.Equal("Development", builder.Environment.EnvironmentName);
            Assert.Null(builder.Configuration["Parameters:developer"]);
            Assert.Null(builder.Configuration["Parameters:legacy"]);
            Assert.Equal(builder.UserSecretsManager.FilePath, builder.Configuration[secretsFileKey]);
            Assert.True(builder.UserSecretsManager.TrySetSecret("Parameters:developer", "isolated"));
            Assert.True(builder.UserSecretsManager.TryDeleteSecret("Parameters:developer"));
            Assert.Equal(originalAspireFile, File.ReadAllText(developerFile));
            Assert.Equal(legacyContents, File.ReadAllText(legacyFile));
        }
        finally
        {
            Environment.SetEnvironmentVariable(appDataKey, appData);
            Environment.SetEnvironmentVariable(secretsFileKey, ambientSecretsFile);
            Environment.SetEnvironmentVariable(secretsIdKey, ambientSecretsId);
            directory.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task IsolatedDcpLaunchDoesNotInheritAppHostSecretSettings()
    {
        const string fileKey = "ASPIRE_SECRETS_FILE";
        const string idKey = "ASPIRE_USER_SECRETS_ID";
        const string unrelatedKey = "TEST_WORKLOAD_ENVIRONMENT_PROBE";
        var file = Environment.GetEnvironmentVariable(fileKey);
        var id = Environment.GetEnvironmentVariable(idKey);
        var unrelated = Environment.GetEnvironmentVariable(unrelatedKey);
        var directory = Directory.CreateTempSubdirectory();
        var ambientFile = Path.Combine(directory.FullName, "developer.json");
        try
        {
            Environment.SetEnvironmentVariable(fileKey, ambientFile);
            Environment.SetEnvironmentVariable(idKey, "developer-secret-id");
            Environment.SetEnvironmentVariable(unrelatedKey, "preserved");
            var cliPath = typeof(TestingBuilderSecretsEnvironmentTests).Assembly.Location;
            string[] args = [$"--DcpPublisher:CliPath={cliPath}", "--environment=Production", "--crash-after-build"];
            await using var isolated = await DistributedApplicationTestingBuilder.CreateAsync<Projects.TestingAppHost1_AppHost>(
                new() { IsolateAppHostState = true }, args, TestContext.Current.CancellationToken);
            await using var app = await isolated.BuildAsync(TestContext.Current.CancellationToken);
            var spec = app.Services.GetRequiredService<DcpHost>().CreateDcpProcessSpec(app.Services.GetRequiredService<Locations>());

            Assert.False(spec.InheritEnv);
            Assert.DoesNotContain(spec.EnvironmentVariables.Keys, key =>
                key.Equals(fileKey, StringComparison.OrdinalIgnoreCase) || key.Equals(idKey, StringComparison.OrdinalIgnoreCase));
            Assert.Equal("preserved", spec.EnvironmentVariables[unrelatedKey]);
            Assert.Equal(ambientFile, Environment.GetEnvironmentVariable(fileKey));
            Assert.Equal("developer-secret-id", Environment.GetEnvironmentVariable(idKey));
        }
        finally
        {
            Environment.SetEnvironmentVariable(fileKey, file);
            Environment.SetEnvironmentVariable(idKey, id);
            Environment.SetEnvironmentVariable(unrelatedKey, unrelated);
            directory.Delete(recursive: true);
        }
    }
}

[CollectionDefinition(Name, DisableParallelization = true)]
public class AppHostSecretsEnvironmentCollection
{
    public const string Name = "AppHost secrets environment";
}
