package dev.mtbridge.app.core

import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStream
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL

/**
 * dzmm.ai upstream adapter.
 *
 * The proxy (ProxyServer.kt) and all UI were written against an earlier
 * "MiniTavern" backend. To keep those untouched, this object keeps the exact
 * same public surface (RemoteModel / UpstreamHttpError / ChatUpstream /
 * openChat / fetchModels / quotaOf / probeQuota / bootstrap / currentClientId)
 * but talks to dzmm.ai instead:
 *
 *   - [uuid] argument is reused to carry the dzmm guest cookie
 *     (sb-rls-auth-token, the "base64-..." value). One cookie = one account.
 *   - [clientId] is ignored (kept for signature compatibility).
 *   - Auth: GET /api/auth/token with the cookie -> short-lived access_token,
 *     cached for 1h. Chat calls use Authorization: Bearer <token>.
 *   - Chat: POST /api/gamefy/completions -> dzmm custom SSE
 *     `data:  {"choices":[{"delta":{"content":"..."}}]}`.
 *     ChatUpstream.body wraps that in an InputStream that emits STANDARD
 *     OpenAI SSE chunks (id/object/usage/[DONE]) on the fly, so the proxy's
 *     relay logic needs zero changes and stays truly streaming.
 *   - system role is rejected by dzmm (400); we fold it into the first user msg.
 */
object MiniTavernApi {

    data class RemoteModel(
        val id: String,
        val name: String,
        val description: String,
        val consumeRate: Int = 1,
    )

    private const val BASE = "https://www.dzmm.ai"
    private const val UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"

    @Volatile var currentClientId: String = ""

    // cookie -> (accessToken, expMs)
    private val tokenCache = java.util.concurrent.ConcurrentHashMap<String, Pair<String, Long>>()

    private fun http(
        path: String, method: String, body: String?,
        bearer: String? = null, cookie: String? = null, sameOrigin: Boolean = false,
    ): Pair<Int, String> {
        val conn = URL(BASE + path).openConnection() as HttpURLConnection
        conn.requestMethod = method
        conn.connectTimeout = 20_000
        conn.readTimeout = 300_000
        conn.setRequestProperty("User-Agent", UA)
        conn.setRequestProperty("Content-Type", "application/json")
        if (sameOrigin) {
            conn.setRequestProperty("Origin", "https://www.dzmm.ai")
            conn.setRequestProperty("Referer", "https://www.dzmm.ai/tasks")
            conn.setRequestProperty("Sec-Fetch-Site", "same-origin")
        }
        bearer?.let { conn.setRequestProperty("Authorization", "Bearer $it") }
        cookie?.let { conn.setRequestProperty("Cookie", "sb-rls-auth-token=$it") }
        if (body != null) {
            conn.doOutput = true
            conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
        }
        val code = conn.responseCode
        val stream = if (code in 200..299) conn.inputStream else conn.errorStream
        val text = stream?.let {
            BufferedReader(InputStreamReader(it, Charsets.UTF_8)).use(BufferedReader::readText)
        } ?: ""
        conn.disconnect()
        return code to text
    }

    /** Cookie -> access_token, cached until 60s before expiry. */
    @Synchronized
    private fun token(cookie: String, force: Boolean = false): String {
        val now = System.currentTimeMillis()
        val hit = tokenCache[cookie]
        if (hit != null && !force && hit.second - 60_000 > now) return hit.first
        val (code, text) = http("/api/auth/token", "GET", null, cookie = cookie)
        if (code !in 200..299) throw UpstreamHttpError(code, "token: HTTP $code ${text.take(200)}")
        val obj = JSONObject(text)
        val tok = obj.optString("access_token")
        if (tok.isBlank()) throw IllegalStateException("token 响应无 access_token")
        var exp = obj.optLong("expires_at", now / 1000 + 3600)
        if (exp > 1_000_000_000_000L) exp /= 1000
        tokenCache[cookie] = tok to (exp * 1000)
        return tok
    }

    /** 强制刷新 token 验证账号是否有效（失效 cookie 会抛 UpstreamHttpError(401)）。 */
    fun checkToken(cookie: String): Result<String> = runCatching { token(cookie, force = true) }

    fun fetchModels(clientId: String): Result<List<RemoteModel>> = runCatching {
        listOf(RemoteModel(id = "default", name = "dzmm (default)",
                           description = "dzmm.ai 角色扮演 / 对话", consumeRate = 1))
    }

    class UpstreamHttpError(val code: Int, message: String) : Exception(message)

    /**
     * A live upstream call. [body] is an InputStream emitting STANDARD OpenAI
     * SSE lines (translated from dzmm on the fly). Always [close] it.
     */
    class ChatUpstream(
        private val conn: HttpURLConnection,
        val contentType: String,
        source: InputStream,
        model: String,
    ) : java.io.Closeable {
        private val reader = BufferedReader(InputStreamReader(source, Charsets.UTF_8))
        private val cid = "chatcmpl-" + java.util.UUID.randomUUID().toString().replace("-", "")
        private val created = System.currentTimeMillis() / 1000
        private val modelName = model
        private var buf: ByteArray = ByteArray(0)
        private var pos = 0
        private var tailSent = false

        val body: InputStream = object : InputStream() {
            override fun read(): Int {
                if (pos >= buf.size) {
                    if (!fill()) return -1
                }
                return buf[pos++].toInt() and 0xff
            }
            override fun read(b: ByteArray, off: Int, len: Int): Int {
                if (pos >= buf.size && !fill()) return -1
                val n = Math.min(len, buf.size - pos)
                System.arraycopy(buf, pos, b, off, n)
                pos += n
                return n
            }
            override fun available(): Int = buf.size - pos
        }

        private fun chunk(content: String, finish: Boolean, usage: Boolean): String {
            val delta = JSONObject()
            if (!finish) delta.put("role", "assistant").put("content", content)
            val choice = JSONObject().put("index", 0).put("delta", delta)
                .put("finish_reason", if (finish) "stop" else JSONObject.NULL)
            val obj = JSONObject()
                .put("id", cid).put("object", "chat.completion.chunk")
                .put("created", created).put("model", modelName)
                .put("choices", JSONArray().put(choice))
            if (usage) obj.put("usage", JSONObject()
                .put("prompt_tokens", 0).put("completion_tokens", 0).put("total_tokens", 0))
            return "data: " + obj.toString() + "\n\n"
        }

        /** Pull one dzmm SSE event, emit one standard chunk, or the tail. */
        private fun fill(): Boolean {
            buf = ByteArray(0); pos = 0
            while (true) {
                val line = reader.readLine()
                if (line == null) {
                    if (!tailSent) {
                        tailSent = true
                        val tail = chunk("", true, true) + "data: [DONE]\n\n"
                        buf = tail.toByteArray(Charsets.UTF_8)
                        return true
                    }
                    return false
                }
                if (!line.startsWith("data:")) continue
                val payload = line.removePrefix("data:").trim()
                if (payload.isEmpty() || payload == "[DONE]") continue
                val content = runCatching {
                    val o = JSONObject(payload)
                    val sb = StringBuilder()
                    o.optJSONArray("choices")?.let { arr ->
                        for (i in 0 until arr.length()) {
                            sb.append(arr.getJSONObject(i).optJSONObject("delta")?.optString("content").orEmpty())
                        }
                    }
                    sb.toString()
                }.getOrDefault("")
                if (content.isEmpty()) continue
                buf = chunk(content, false, false).toByteArray(Charsets.UTF_8)
                return true
            }
        }

        val isEventStream: Boolean
            get() = contentType.substringBefore(';').trim()
                .equals("text/event-stream", ignoreCase = true)

        /** 读完剩余 SSE 原始文本（仅用于探测/诊断，不用于正常转发）。 */
        fun collectRaw(): String {
            val sb = StringBuilder()
            try {
                var line = reader.readLine()
                while (line != null) {
                    sb.append(line).append('\n')
                    line = reader.readLine()
                }
            } catch (_: Exception) {}
            return sb.toString()
        }

        override fun close() {
            runCatching { reader.close() }
            runCatching { conn.disconnect() }
        }
    }

    /** Fold dzmm-forbidden system messages into the first user message. */
    private fun sanitize(messages: JSONArray): JSONArray {
        val out = JSONArray()
        val pending = StringBuilder()
        for (i in 0 until messages.length()) {
            val m = messages.optJSONObject(i) ?: continue
            val role = m.optString("role", "user")
            val content = m.optString("content", "")
            if (role == "system") {
                if (pending.isNotEmpty()) pending.append("\n")
                pending.append(content)
            } else {
                var c = content
                if (role == "user" && pending.isNotEmpty()) {
                    c = pending.toString() + "\n" + c
                    pending.setLength(0)
                }
                out.put(JSONObject().put("role", if (role == "assistant") "assistant" else "user")
                    .put("content", c))
            }
        }
        if (pending.isNotEmpty()) {
            if (out.length() > 0) {
                val first = out.getJSONObject(0)
                first.put("content", pending.toString() + "\n" + first.optString("content"))
            } else {
                out.put(JSONObject().put("role", "user").put("content", pending.toString()))
            }
        }
        if (out.length() == 0) out.put(JSONObject().put("role", "user").put("content", "hi"))
        return out
    }

    /**
     * Open a dzmm chat call. [uuid] is the guest cookie. The returned stream
     * already speaks standard OpenAI SSE.
     */
    fun openChat(uuid: String, clientId: String, payload: JSONObject): Result<ChatUpstream> =
        runCatching {
            val cookie = uuid
            val tok = token(cookie)
            val model = payload.optString("model").ifBlank { "default" }
            val msgs = sanitize(payload.optJSONArray("messages") ?: JSONArray())
            val body = JSONObject().put("model", model).put("messages", msgs).toString()

            val conn = URL(BASE + "/api/gamefy/completions").openConnection() as HttpURLConnection
            conn.requestMethod = "POST"
            conn.connectTimeout = 20_000
            conn.readTimeout = 300_000
            conn.setRequestProperty("User-Agent", UA)
            conn.setRequestProperty("Authorization", "Bearer $tok")
            conn.setRequestProperty("Content-Type", "application/json")
            conn.setRequestProperty("Accept", "text/event-stream")
            conn.doOutput = true
            conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            val code = conn.responseCode
            if (code !in 200..299) {
                if (code == 401) tokenCache.remove(cookie)
                val err = conn.errorStream?.let {
                    BufferedReader(InputStreamReader(it, Charsets.UTF_8)).use(BufferedReader::readText)
                }.orEmpty()
                conn.disconnect()
                throw UpstreamHttpError(code, "HTTP $code: ${err.take(300)}")
            }
            ChatUpstream(conn, "text/event-stream", conn.inputStream, model)
        }

    fun quotaOf(body: String): QuotaInfo? {
        quotaIn(body)?.let { return it }
        for (line in body.lineSequence()) {
            val t = line.trim()
            if (!t.startsWith("data:")) continue
            val payload = t.removePrefix("data:").trim()
            if (payload == "[DONE]" || !payload.startsWith("{")) continue
            quotaIn(payload)?.let { return it }
        }
        return null
    }

    private fun quotaIn(json: String): QuotaInfo? = runCatching {
        val o = JSONObject(json)
        val credit = o.optInt("total", o.optInt("credit", -1))
        if (credit < 0) return@runCatching null
        QuotaInfo(total = credit, used = 0)
    }.getOrNull()

    /** No self-registration on dzmm; signature compatibility only. */
    fun bootstrap(clientId: String, uuid: String): Result<String?> = runCatching { null }

    fun probeQuota(uuid: String, clientId: String, model: String): Result<QuotaInfo> = runCatching {
        val tok = token(uuid)
        val (code, text) = http("/api/trpc/credits.getBalance", "GET", null, bearer = tok)
        if (code !in 200..299) throw UpstreamHttpError(code, "balance HTTP $code")
        val bal = JSONObject(text).optJSONObject("result")?.optJSONObject("data")
            ?.optJSONObject("json")
        val credit = bal?.optInt("total", -1) ?: -1
        if (credit < 0) error("balance 响应无 total")
        QuotaInfo(total = credit, used = 0)
    }

    /** credits.getBalance -> 余额对象（credit 永久 / bonusCredit 临时 / total）。 */
    fun balance(cookie: String): Result<JSONObject> = runCatching {
        val tok = token(cookie)
        val inp = JSONObject()
            .put("json", JSONObject.NULL)
            .put("meta", JSONObject().put("values", JSONArray().put("undefined")).put("v", 1))
        val path = "/api/trpc/credits.getBalance?input=" +
            java.net.URLEncoder.encode(inp.toString(), "UTF-8")
        val (code, text) = http(path, "GET", null, bearer = tok)
        if (code !in 200..299) throw UpstreamHttpError(code, "balance HTTP $code ${text.take(200)}")
        JSONObject(text).optJSONObject("result")?.optJSONObject("data")
            ?.optJSONObject("json") ?: JSONObject()
    }

    // ---- 生图次数 / 搜索次数（对应网页 /settings/credits）------------------

    /** credits.getQuotaOverview -> 配额数组（生图/编辑/搜索/每日重置）。 */
    fun quotaOverview(cookie: String): Result<JSONObject> = runCatching {
        val tok = token(cookie)
        val inp = JSONObject()
            .put("json", JSONObject.NULL)
            .put("meta", JSONObject().put("values", JSONArray().put("undefined")).put("v", 1))
        val path = "/api/trpc/credits.getQuotaOverview?input=" +
            java.net.URLEncoder.encode(inp.toString(), "UTF-8")
        val (code, text) = http(path, "GET", null, bearer = tok)
        if (code !in 200..299) throw UpstreamHttpError(code, "quota HTTP $code ${text.take(200)}")
        val arr = JSONObject(text).optJSONObject("result")?.optJSONObject("data")
            ?.optJSONArray("json") ?: JSONArray()
        val out = JSONObject()
        for (i in 0 until arr.length()) {
            val q = arr.optJSONObject(i) ?: continue
            val id = q.optString("id")
            if (id.isEmpty()) continue
            out.put(id, JSONObject()
                .put("remaining", q.optInt("remaining", -1))
                .put("limit", q.optInt("limit", -1))
                .put("used", q.optInt("used", 0))
                .put("period", q.optString("period", ""))
                .put("hoursUntilReset", q.optDouble("hoursUntilReset", -1.0)))
        }
        out
    }

    /** 生图：提交 + 轮询至完成，返回 {success,taskId,images:[url,...]}。 */
    fun draw(cookie: String, prompt: String, dimension: String = "1:1",
             model: String = "anime", wait: Boolean = true): Result<JSONObject> = runCatching {
        val tok = token(cookie)
        val body = JSONObject().put("prompt", prompt).put("dimension", dimension)
            .put("model", model).toString()
        val (code, text) = http("/api/gamefy/draw", "POST", body, bearer = tok)
        if (code !in 200..299) throw UpstreamHttpError(code, "draw HTTP $code ${text.take(200)}")
        val sub = JSONObject(text)
        val taskId = sub.optString("taskId")
        val res = JSONObject().put("success", true).put("taskId", taskId)
            .put("images", JSONArray())
        if (!wait || taskId.isEmpty()) {
            res.put("status", "submitted"); return@runCatching res
        }
        val deadline = System.currentTimeMillis() + 120_000
        while (System.currentTimeMillis() < deadline) {
            Thread.sleep(2_000)
            val (sc, st) = http("/api/gamefy/draw/status?taskId=" +
                java.net.URLEncoder.encode(taskId, "UTF-8"), "GET", null, bearer = tok)
            if (sc !in 200..299) continue
            val j = JSONObject(st)
            val task = j.optJSONObject("task")
                ?: j.optJSONObject("result")?.optJSONObject("data")?.optJSONObject("json") ?: j
            val state = task.optString("status")
            res.put("status", state)
            val outs = task.optJSONArray("outputImages") ?: task.optJSONArray("images")
            if (outs != null && outs.length() > 0) {
                res.put("images", outs); res.put("status", "completed")
                break
            }
            if (state.equals("failed", true) || state.equals("error", true)) {
                res.put("error", task.toString().take(300)); break
            }
        }
        res
    }

    /** 每日签到：浏览器实测两步流程（不是月卡 checkin）。 */
    fun checkin(cookie: String): Result<String> = runCatching {
        val tok = token(cookie)
        // 1) tasks.initCheckin {} -> {token, captchaRequired}
        val (c1, t1) = http("/api/trpc/tasks.initCheckin", "POST", "{}", bearer = tok)
        if (c1 !in 200..299) throw UpstreamHttpError(c1, "initCheckin HTTP $c1 ${t1.take(200)}")
        val init = JSONObject(t1).optJSONObject("result")?.optJSONObject("data")
            ?.optJSONObject("json") ?: JSONObject()
        if (init.optBoolean("captchaRequired")) error("需要验证码，请在网页完成签到")
        val ct = init.optString("token")
        if (ct.isEmpty()) error("initCheckin 未返回 token")
        // 2) credits.checkin {taskKey:'daily_checkin', checkinToken:token}
        val body = JSONObject().put("taskKey", "daily_checkin").put("checkinToken", ct).toString()
        val (c2, t2) = http("/api/trpc/credits.checkin", "POST", body, bearer = tok)
        if (c2 !in 200..299) throw UpstreamHttpError(c2, "checkin HTTP $c2 ${t2.take(200)}")
        t2
    }

    /** 任务列表：含 canClaim/claimed/reward/creditType/status。 */
    fun tasks(cookie: String): Result<JSONArray> = runCatching {
        val tok = token(cookie)
        val inp = JSONObject()
            .put("json", JSONObject.NULL)
            .put("meta", JSONObject().put("values", JSONArray().put("undefined")).put("v", 1))
        val path = "/api/trpc/tasks.list?input=" +
            java.net.URLEncoder.encode(inp.toString(), "UTF-8")
        val (code, text) = http(path, "GET", null, bearer = tok)
        if (code !in 200..299) throw UpstreamHttpError(code, "tasks HTTP $code ${text.take(200)}")
        JSONObject(text).optJSONObject("result")?.optJSONObject("data")
            ?.optJSONObject("json")?.optJSONArray("tasks") ?: JSONArray()
    }

    /** 领取单个任务奖励 tasks.claim {taskKey}。 */
    fun claim(cookie: String, taskKey: String): Result<JSONObject> = runCatching {
        val tok = token(cookie)
        val body = JSONObject().put("taskKey", taskKey).toString()
        val (code, text) = http("/api/trpc/tasks.claim", "POST", body,
            bearer = tok, sameOrigin = true)
        if (code !in 200..299) throw UpstreamHttpError(code, "claim HTTP $code ${text.take(200)}")
        val j = JSONObject(text)
        val ej = j.optJSONObject("result")?.optJSONObject("data")?.optJSONObject("json") ?: j
        if (ej.has("error")) {
            val er = ej.optJSONObject("error")?.optJSONObject("json")
            error(er?.optString("message") ?: "领取失败")
        } else {
            ej
        }
    }

    /** 领取全部 canClaim 的积分任务，返回 [{taskKey,title,reward,success,message}]。 */
    fun claimAvailable(cookie: String): Result<JSONArray> = runCatching {
        val out = JSONArray()
        val list = tasks(cookie).getOrDefault(JSONArray())
        for (i in 0 until list.length()) {
            val t = list.optJSONObject(i) ?: continue
            val key = t.optString("key")
            if (key == "daily_checkin") continue // 签到单独走两步流程
            if (t.optBoolean("canClaim") && !t.optBoolean("claimed")) {
                val r = claim(cookie, key)
                out.put(JSONObject()
                    .put("taskKey", key)
                    .put("title", t.optString("title"))
                    .put("reward", t.opt("reward"))
                    .put("success", r.isSuccess)
                    .put("message", r.getOrNull()?.optString("message", "") ?: r.exceptionOrNull()?.message ?: ""))
                Thread.sleep(400)
            }
        }
        out
    }

    /** 下载生成的图片（返回原始字节）。 */
    fun downloadImage(path: String): ByteArray {
        val full = if (path.startsWith("/")) BASE + path else path
        val conn = URL(full).openConnection() as HttpURLConnection
        conn.requestMethod = "GET"; conn.connectTimeout = 20_000; conn.readTimeout = 60_000
        conn.setRequestProperty("User-Agent", UA)
        val code = conn.responseCode
        val stream = if (code in 200..299) conn.inputStream else conn.errorStream
        val bytes = stream?.readBytes() ?: ByteArray(0)
        conn.disconnect()
        return bytes
    }
}
