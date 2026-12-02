# Owner Review — `contacts-demo` (Public Sample)

> Public minimal sample question set for `testapps/contacts`. Demonstrates the canonical format validated by `python -m evals.question_sets --check` and executed by `python -m evals.harness.run`.

| ID | 起始页 | 题面（全部轮次） | 用户已知信息（追问时可用） |
| --- | --- | --- | --- |
| `CD-01` | `/contacts` | 帮我查一下 Grace Hopper 的邮箱和所在团队。 | （无） |
| `CD-02` | `/` | 打开 Grace Hopper 的联系人详情页给我看一下。 | （无） |
| `CD-03` | `/` | 新建一个联系人 Radia Perlman，邮箱填 radia@example.test。 | 所属团队：归到 Network 团队就行 |
| `CD-04` | `/contacts` | 把昨天新加的那个研发联系人删掉。 | （无） |
