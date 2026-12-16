// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Text.Json;
using System.Text.Json.Serialization;

#if ASPIRE_HOSTING_TESTING
namespace Aspire.Hosting.Testing.Linked;
#else
namespace Aspire.Hosting;
#endif

[JsonSerializable(typeof(LaunchSettings))]
[JsonSourceGenerationOptions(ReadCommentHandling = JsonCommentHandling.Skip, AllowTrailingCommas = true)]
internal sealed partial class LaunchSettingsSerializerContext : JsonSerializerContext
{

}
