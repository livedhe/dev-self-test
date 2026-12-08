# Java 单测规则

适用于 Maven 或 Gradle 构建的 Java 项目。先按 project-profile.md 检测版本，再套用下面的规则；项目自测配置里的约定优先。

## 1. 先检测，不要假设

| 项 | 检测方式 | 影响 |
|---|---|---|
| JUnit 版本 | 依赖里是 `junit:junit`（4）还是 `junit-jupiter`（5） | 4 用 `org.junit.Test`、`@RunWith(MockitoJUnitRunner.class)`、`@Before/@After`；5 用 `@ExtendWith(MockitoExtension.class)`、`@BeforeEach/@AfterEach` |
| Java 版本 | `java.version` 等 | 8 不能用 `var`、`List.of`、`Map.of`、`Optional.isEmpty`，用 `Collections.singletonList`、`Arrays.asList` |
| Mockito 版本 | 依赖树（`mvn dependency:tree` 或 `./gradlew dependencies`）里的 `mockito-core` | 2.x 默认不能模拟静态方法和 final 类（需要 `mockito-inline`）；3.4+ 起有 `mockStatic`，但需 `mockito-inline` |
| 断言库 | 是否有 `assertj-core` | 有则用 AssertJ；没有则用项目已有的断言 |
| Spring 测试工具 | 是否有 `spring-test` | 有则可用 `ReflectionTestUtils` 设置私有字段 |

测试类里的框架写法以项目已有测试为准。不要在一个项目里混用 JUnit 4 和 5。

## 2. 框架使用

- 单元测试不使用 `@SpringBootTest`、`@DataJpaTest` 等需要启动容器的注解。
- 用 Mockito 的注解注入时，`@InjectMocks` 只注入有对应 Mock 的字段，没有 Mock 的字段（线程池、信号量、重试模板等）会保持 `null` 或初始值。需要时用 `ReflectionTestUtils.setField` 显式设置，或在测试里补一个对应的 `@Mock`。
- 严格模式（`MockitoJUnitRunner` 默认严格）会因为未使用的 stub 报错。通用前置 stub 若部分用例用不到，用 `lenient()`；用例专属的 stub 不要加 `lenient()`。
- 验证"锁过期时间""重试次数""超时值"这类配置化参数时，断言具体值（例如 `eq(60L)`），不要用 `anyLong()`；否则修改这个值的需求没有任何测试能发现。

## 3. 金额与数值

- 金额用 `new BigDecimal("100.00")` 或 `BigDecimal.valueOf`，禁止 `new BigDecimal(double)`。
- 金额比较用 `isEqualByComparingTo`，不用 `isEqualTo`，避免 `1.0` 与 `1.00` 因 scale 不同误判。
- 舍入断言同时覆盖"不足一个最小单位"和"刚好进位"的数值，确认舍入方式。

## 4. 静态方法、final 类与上下文

- 静态工具方法：不模拟，用真实实现。
- 静态或线程上下文（登录态等）：在测试里按框架提供的方式设置，`@After`（JUnit 5 为 `@AfterEach`）里清理。设置方式不明确时先问用户。
- 无法模拟的 final 类：构造真实对象；成本高时标 🔎。
- 需要 `mockito-inline` 等新依赖时先问用户，不修改构建文件。

## 5. 异步与并发

- 需要真实线程池时，在测试里创建，`@After` 里 `shutdownNow()`。
- 验证"线程池拒绝提交"：先 `shutdown()` 再提交，让它抛出拒绝异常。
- 验证"许可或锁在失败路径被归还"：用真实的 `Semaphore` 或计数器，断言 `availablePermits()` 回到初始值。
- 验证线程中断：先 `Thread.currentThread().interrupt()` 再调用，断言中断标志仍在，最后用 `Thread.interrupted()` 清除（放在 `@After` 里更稳妥）。
- 不使用 `Thread.sleep` 等待异步结果；等待返回的 `Future` / `CompletableFuture`。

## 6. 时间

- 被测代码使用 `Clock` 或显式 `ZoneId` 时，注入固定 `Clock`。
- 不依赖 `LocalDate.now()`；跨天、月末、闰年、时区差一天的场景各写一个用例。

## 7. 异常断言

使用 `assertThatThrownBy(...).isInstanceOf(...).hasMessageContaining(...)`；没有 AssertJ 时用项目已有写法。

## 8. 运行与报告

- Maven：`mvn test -Dtest=XxxTest`，多模块加 `-pl {模块}`；同一仓库内模块依赖需要先 `install` 时按项目自测配置执行。
- Gradle：`./gradlew test --tests XxxTest`。
- 报告：Maven 为 `{模块}/target/surefire-reports/TEST-*.xml`，Gradle 为 `build/test-results/test/*.xml`。每个 `<testcase>` 下有 `<failure>`、`<error>`、`<skipped>` 则对应失败、报错、跳过，否则通过。
- `mvn` 不在 PATH 时先找项目的 `./mvnw`，再询问用户指定路径。
- 需要核对分支覆盖时，可以用命令行方式调用 JaCoCo，不改构建文件，见 [coverage.md](../coverage.md)。
