# Contributing Guidelines

Thank you for your interest in contributing to this project. Whether it is a bug report, a new
feature, a correction or an additional test, we welcome contributions from the community.

Please read this document before submitting an issue or a pull request, so that we have the
information we need to respond to your contribution effectively.

## Reporting bugs and requesting features

Use the GitHub issue tracker to report bugs or suggest features. Before you file a new issue,
check the existing open and recently closed issues to make sure the problem has not already been
reported.

When you file an issue, include as much of the following as you can:

* A reproducible description of the problem, with the exact command or notebook cell you ran.
* The version of the script (`python efs_cost_estimate.py --version`) and of Python.
* The environment you ran it in (EC2, a Kubernetes pod, another Linux host) and how the file
  system is mounted (for example `mount -t efs`, or the EFS CSI driver).
* The Region and the EFS throughput mode of the file system.
* The report the script printed, with any paths or file system IDs that you consider sensitive
  removed.

If the estimate differs from CloudWatch metrics or your bill, include the CloudWatch values you
compared against (`DataReadIOBytes`, `DataWriteIOBytes`, `MetadataIOBytes`, `StorageBytes`), the
time window and the Region.

## Contributing via pull requests

Before you send a pull request:

1. Work against the latest `main` branch.
2. Check the open and recently merged pull requests to make sure nobody else is working on the
   same change.
3. Open an issue to discuss significant work before you start it.

To send a pull request:

1. Fork the repository.
2. Make your change. Keep it focused, and match the style of the existing code.
3. Add or update tests for the behavior you changed. The script uses only the Python standard
   library, and the tests use `unittest`. Do not add runtime dependencies.
4. Run the checks listed in the [README](README.md#running-the-tests-and-checks) and make sure
   they pass.
5. Commit with a clear message, and open the pull request.
6. Respond to any automated check failures and to review comments.

GitHub provides documentation on [forking a repository](https://help.github.com/articles/fork-a-repo/)
and [creating a pull request](https://help.github.com/articles/creating-a-pull-request/).

## Finding contributions to work on

Looking at the existing issues is a good way to find something to work on. Issues labeled
`help wanted` are a good place to start.

## Code of Conduct

This project has adopted the [Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
For more information see the [Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or contact
opensource-codeofconduct@amazon.com with any additional questions or comments.

## Security issue notifications

If you discover a potential security issue in this project, we ask that you notify AWS/Amazon
Security via our [vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/).
Please do **not** create a public GitHub issue.

## Licensing

See the [LICENSE](LICENSE) file for our project's licensing. We will ask you to confirm the
licensing of your contribution.
