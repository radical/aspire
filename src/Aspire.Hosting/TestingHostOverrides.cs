// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Microsoft.Extensions.Configuration;

namespace Aspire.Hosting;

internal sealed record TestingHostOverrides(string? StateRoot, Action<ConfigurationManager>? ConfigureOperation);
