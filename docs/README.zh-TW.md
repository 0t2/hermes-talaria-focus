<div align="center">

<img src="images/icon.svg" width="72" height="72" alt="">

# Talaria Focus

**代理的問題，出現在你交代工作的那個對話**

[Hermes Agent](https://github.com/NousResearch/hermes-agent) 的外掛，工作在等你、做完了或停住了，它會告訴你。<br>
在同一個對話回答，它就把你的話寫回 Multica 工單或 Hermes 看板卡。

<a href="../README.md"><kbd>&nbsp;English&nbsp;</kbd></a>
<a href="README.zh-TW.md"><kbd>&nbsp;<b>繁體中文</b>&nbsp;</kbd></a>

[安裝](#安裝) · [更新紀錄](../CHANGELOG.md) · [Talaria Android 版](https://github.com/0t2/hermes-talaria-android) · [Talaria 網頁版](https://github.com/0t2/hermes-talaria-web)

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](../LICENSE)

</div>

<br>

**TL;DR**

- 你在 Hermes 的對話裡交代工作。需要你的時候，問題會照原文出現在那個對話。
- 你在那裡回答。你的話會寫進工單或看板卡，並附上一則回執。
- 代理因為 Multica 的交接上限而停住時，外掛會自己請它們接續，一張工單 24 小時內最多三次。
- 沒有 Multica 的話，只處理 Hermes 看板也能用。
- 它在對話、看板和終端機裡寫的文字，目前都是繁體中文。
- 要安裝的話，把[下面的 prompt](#讓你的-hermes-來設定) 交給你的 Hermes：它會檢查環境、裝好外掛，並送出一則測試訊息。

> [!NOTE]
> Talaria 是非官方客戶端，並非由 Nous Research 製作、背書或支援。

## 它會告訴你什麼

外掛大約每分鐘看一次 Multica 和你的 Hermes 看板。遇到下面的情況，它會寫到交代工作的那個對話：

| 發生什麼事 | 它怎麼做 |
|---|---|
| 工單在等你決定，或做好等你看 | 等 5 分鐘。情況沒變，就把問題原文給你看。 |
| 同上，但代理還在做，而且工單還沒標成 blocked 或 in review，或只是順帶提到你 | 等代理停下來才說。代理附了預覽連結而沒有提問的話，最多等 30 分鐘。 |
| 整件工作做完 | 過 5 分鐘後通知一次。子工單不會逐一通知，你自己關掉的工單也不會。 |
| 四張以上同一批的工單 | 最後一張做完時通知一次。十分鐘內一起開、標題到第一個數字為止開頭相同的，算同一批。 |
| 代理碰到 Multica 的交接上限而停住 | 先請它們接續，接不上才告訴你。見[停住的工作](#停住的工作)。 |
| 執行失敗、代理的額度用完，或它的機器離線 | 過 5 分鐘後告訴你原因。 |
| [寫了對話編號](#在工單上寫對話編號)的工單在 in review，而且最後一則留言是代理寫的 | 過 5 分鐘後把那則留言給你看，沒提到你也一樣。它或底下的工單有代理在跑、在等你或排了時間的不算。 |
| 其他寫了對話編號的工單，連同底下的工單，2 小時沒有動靜。在 in review、但最後說話的是你，也算 | 通知一次，條件同上。在等事件、同事或別的工單時，這一項和上一項都等到 24 小時。 |
| Hermes 看板卡停下來問你 | Hermes 本來就會送出訊息，外掛把問題原文放進同一則。 |

排到一小時以後才繼續的工作不會傳訊息，只列在[看板](#看板)上，寫明繼續的時間。

同一個對話的幾件事會合成一則。對話剛有別的回覆時，外掛會等大約一分鐘。對話正在忙的話，它會等那則回覆跑完，最多十分鐘，之後就把訊息交給 Hermes 送達。

告訴你這些情況的訊息，開頭都是 `Focus · `。Hermes 看板卡做完或失敗時，由對話自己的代理回報，外掛會在最前面加一行，用同樣的開頭寫明卡片的狀態。同一個對話還有別張卡在進行時，做完的那張回報時不加這一行。停住的卡片一定會加；回報裡講到要你回答的事，或整件工作已經做完，也會加。Talaria Android App 可以靠這個開頭，只在有這種訊息，或代理在對話裡等你時才通知你。

排程工作的結果如果是代理寫的，最前面也會加一行 `Focus · 排程「工作名稱」：`。這包括工作自己的執行結果，以及腳本的輸出送到 Bot Chat 後代理寫的回覆。腳本的輸出送到其他地方或只留在本機時，不會經過代理，所以沒有這個開頭。代理沒有事情要回報，或代理自己的執行失敗時，也不會加。腳本失敗、錯誤送到 Bot Chat 時，代理在那裡的回覆仍然會加。

安裝時就已經在等你的事，只會列在[看板](#看板)上。

## 在工單上寫對話編號

外掛是透過交代工作的 Hermes 看板卡，找到工單屬於哪個對話。開單的代理也可以直接把對話寫在工單上，這樣最準，也不需要看板卡：

```bash
multica issue metadata set LAB-12 --key hermes_chat --type string \
  --value "default/$HERMES_SESSION_CHAT_ID"
```

把 `default` 換成那個 profile 的名稱。底下的工單算同一個對話，不用再寫。只有寫了對話編號的工單，才會檢查是不是太久沒有動靜，也才會在 in review、沒有問你問題時給你看。收到太久沒有動靜的訊息時回 `繼續`，外掛會請專案的 Lead Agent 接著做；專案沒有 Lead Agent 的話，就請最後在這張工單上工作的代理。

## 在對話裡回答

在問題出現的那個對話回覆。外掛會把你的話寫成 Multica 上那個問題底下的留言，或寫到 Hermes 看板卡上並放行那張卡。工作就從那裡繼續。

- **只有一題在等：** 簡短回覆就好，例如 `可以` 或 `ok`。
- **有好幾題在等，或中間聊過別的事：** 寫出單號，例如 `LAB-12 可以`。三位數以上的單號可以只寫數字。
- **在別的對話回答：** 也要寫單號。
- **一則訊息回答好幾件：** 每一件都寫單號，例如 `LAB-12 可以，LAB-13 先不要`。

每個寫回去的回答都有一則回執，開頭是 `Focus：`：

```text
Focus：已照你的話寫回 LAB-12：「可以」。builder 已經接手。
```

意思是你的話 `可以` 已經寫到 LAB-12，而且代理 `builder` 已經接手。還沒有代理開工的話，回執會照實說；過了三分鐘仍然沒有開工，你會再收到一則訊息。

連不上 Multica 時，回執會說你的回答還沒寫回。外掛會繼續試，結果也會在對話裡告訴你。如果連得上 Multica，卻一直寫不進去，它會在一小時後放棄，並請你自己貼上。

不會寫回的有：

- 可能是在回好幾題的回覆。外掛會問你是哪一題。
- 在講別的事的訊息。
- 圖片和檔案，以及和它們一起送出的文字。請自己加到工單。
- 已經不用回的問題。回執會說明。
- 針對舊問題的回答，而工單後來又問了新的事。你會先看到新的問題。
- 助理還在回覆時你送出的訊息。看起來像回答的話，外掛會說它沒有寫回。

沒有回執，就表示外掛沒有寫回任何東西。助理如果說它寫了，外掛發現時會加一行說明沒有寫回。

## 停住的工作

Multica 會限制代理之間交接的次數，有單輪的，也有每日的。工單碰到這種上限而停住時，外掛會寫一則留言，請下一個代理接續。一張工單 24 小時內最多三次，接上了就不會在對話裡打擾你。

遇到下面的情況，它會告訴你，並附上原因：

- 三次都用完了；
- 請求送出三分鐘後，還沒有代理開工；
- 代理已經停用、額度用完，或它的機器離線。

執行失敗的工作不會自動重來。它會告訴你，你可以回 `繼續`，讓它再請代理接一次，或直接寫要怎麼做。

要關掉自動接續：

```sh
hermes -p default talaria-focus restart off
```

`restart on` 會再打開。兩者都在一分鐘內生效。不管開或關，回 `繼續` 都有用。

## 先交給代理處理

預設是每件事都直接告訴你。你也可以指定某個 profile，讓它的代理先看過。它會處理完、退回去繼續做，或整理成一題來問你：

```sh
hermes -p default talaria-focus hand work on
```

| 設定 | 事情先給誰 | 代理處理完之後 |
|---|---|---|
| `off`（預設） | 你 | |
| `on` | 這個 profile 的代理。做完的工作直接告訴你 | 在對話裡告訴你一次，附上代理寫的結果。它把工作退回去時不出聲 |
| `quiet` | 這個 profile 的代理，做完的工作也是 | 不出聲，除非你中途回答過問題 |

`hand` 後面不加東西，就列出每個 profile 的設定。更改在一分鐘內生效。

屬於這個 profile 對話的工單在等你或停住時（`quiet` 還包括做完時），外掛照常先等 5 分鐘，再開一張 Hermes 看板卡給代理，放在名稱是「Focus 交給代理」的看板上。卡片裡有原文、連結和一段固定的說明。Hermes 會在背景讓代理開工。

說明請代理拿結果對照工單的要求。沒問題的話，它在工單上寫結論、設成 done，再結束卡片。缺了什麼的話，它在工單上寫清楚、指名要補的代理，再把工單設回 in progress。合併到 main、上線、花錢、刪除資料、改變範圍，以及要你自己試用、登入或授權的事，它一定要問你。其他的照它自己的規則處理。

- **代理結束了卡片：** 這件事就處理完了。工單上有新的事，才會再提。原本是要你看的或停住的工作，而代理已經把工單退回去繼續做的話，就不出聲，除非你在卡片上回答過問題。如果那時工單上的問題還沒有人回答，就改成來問你，並附上代理寫的內容。你已經在卡片上回答過代理的話，外掛就直接把你的回答寫到工單，後面附上那一題。
- **代理需要你：** 它停下卡片，問你一題。問題會出現在原本的對話，你照常回答。你的話會寫到卡片上，代理接著做。一張卡只能問一次。它問第二次的話，卡片會封存，改成把原本那件事告訴你，並附上那第二題。
- **代理失敗、超過 30 分鐘，或 10 分鐘還沒開工：** 改成把原本那件事告訴你，並註明代理沒接手。代理在做另一張卡的時間不算在 10 分鐘裡。代理已經動過工單的話，就告訴你它做到一半中斷了。

同一張工單一次只有一張卡在代理手上，這段時間工單上的其他事，包括工單做完，都等那張卡結束再處理。你把代理問的那一題從下面說的看板拿掉，它的卡片就會封存，這件事也就結束了。同一張工單 24 小時內最多交給代理五次，之後直接告訴你。代理還沒開工，你就自己回答了工單的話，卡片會收回。碰到交接上限的工作仍然先自動接續，先暫停的工作只列在下面說的看板。

`quiet` 只省掉不需要你的那些訊息。代理問你的問題、中斷的工作，以及你回答之後的結果，仍然會告訴你。其他的，請確定代理有別的方式回報。

那個 profile 也要裝這個外掛。沒有裝的話，它的事只會列在看板，執行 `hand` 時會提醒你。

## 看板

外掛有一塊自己的 Hermes 看板，名稱是「Focus 等你處理」。上面列出它告訴過你、還沒處理完的事，找不到對話或符合的對話不只一個的事，以及先暫停的工作。

- 事情處理完，卡片會自己拿掉。做完的工作多留一天。先暫停的工作留到它繼續為止。
- 請在對話裡回答，不要寫在這些卡片上。
- 你把卡片從看板拿掉，外掛就當作這件事結束了。之後問了新的事，才會再告訴你。
- 讀不到 Multica 或 Focus 關著時，會多一張卡片說明這份清單停在什麼時候。

同一塊看板上還有八張「最近的工作」。那是給 Talaria App 讀的資料：Multica 上卡住、有在做和七天內做完的工單，以及每張的經過。它們不會通知，也不用處理。拿掉的話，外掛會再放回來。

## 安裝

**TL;DR**：每個有對話要收訊息的 profile 執行一行指令。或是把[下面的 prompt](#讓你的-hermes-來設定) 交給你的 Hermes。

你需要 Hermes，而且它的 gateway 要在執行。看板派工也要由 gateway 執行；沒有把 `kanban.dispatch_in_gateway` 設成 `false` 就是這樣。要處理 Multica 的話，同一台機器上要有 `multica` 指令，並且已經登入（`multica login`）。

裝在 default 這個 profile，背景工作在那裡執行：

```sh
hermes -p default plugins install 0t2/hermes-talaria-focus --enable
```

安裝程式會列出三個設定，問要不要現在編輯。按 Enter 就保留預設。

其他有對話要收訊息的 profile，也各執行一次同樣的指令，這裡以 `work` 為例：

```sh
hermes -p work plugins install 0t2/hermes-talaria-focus --enable
```

沒有裝外掛的 profile 收不到訊息，它的事只會列在看板上。

Hermes 每天會檢查一次有沒有新版，並且自己裝上，除非你用 `hermes plugins auto-update off` 關掉。要固定在某一版，就加上 `--ref` 和那個 commit 的 40 個字元。

要確認有沒有裝好，先在任一對話說一句話，等一分鐘，再執行：

```sh
hermes -p default talaria-focus status
hermes -p default talaria-focus test
```

### 讓你的 Hermes 來設定

**TL;DR**：把這段貼到和你的 Hermes 的對話裡。它會檢查你的環境、問你哪些 profile 要收訊息、安裝外掛，並送出一則測試訊息。

```text
在這個 Hermes 上安裝並設定 Talaria Focus。先讀
https://github.com/0t2/hermes-talaria-focus 的 README，再依照下面的步驟進行。
凡是會更動這台機器上 Hermes 以外的東西，都要先問我。重新啟動 gateway 之前也要先問：
重新啟動會中斷正在跑的對話，包括這一個。

1. 只檢查、不更改，並告訴我結果：
   - 你的 Hermes 版本（`hermes --version`；外掛在 1.1.0 上測試過），以及 gateway
     有沒有在執行；
   - default profile 的設定有沒有把 `kanban.dispatch_in_gateway` 設成 false。
     設成 false 時，外掛不會工作；
   - 有哪些 profile（`hermes profile list`）；
   - 這台機器有沒有 `multica` 指令、有沒有登入（`multica auth status`）。沒有的話，
     外掛只處理 Hermes 看板。
   不要把權杖或其他登入資料顯示給我。

2. 告訴我這個外掛會用我的名字在 Multica 留言：我自己的回答，以及代理碰到交接上限而
   停住時的接續請求。問我哪些 profile 要收訊息、要不要自動送出接續請求，然後等我
   回答。`kanban.dispatch_in_gateway` 是 false 的話，問我要不要改成 true。`multica`
   沒有登入的話，請我自己執行 `multica login`。

3. 先裝在 default profile，再裝到我選的每個 profile：
   `HERMES_NONINTERACTIVE=1 hermes -p <profile> plugins install 0t2/hermes-talaria-focus --enable`
   出現來源是 custom、unreviewed 的警告是正常的。如果有其他原因讓安裝停住，把訊息給我
   看，不要繞過。我不要自動接續的話，執行
   `hermes -p default talaria-focus restart off`。

4. 等一分鐘，執行 `hermes -p default talaria-focus status`，把印出來的內容給我看。
   如果顯示執行中，再執行 `hermes -p default talaria-focus test`。測試訊息會在兩分鐘內
   送到我最近用過的對話，不要自己代寫。

5. 最後告訴我怎麼在對話裡回答問題、怎麼暫時關掉外掛
   （`hermes -p default talaria-focus off`，再用 `on` 打開），以及怎麼移除
   （`hermes -p default talaria-focus uninstall`，不要用 `hermes plugins remove`）。
```

## 常用指令

| 指令 | 作用 |
|---|---|
| `hermes -p default talaria-focus status` | 顯示有沒有在執行、上次檢查的時間、讀不讀得到 Multica、自動接續有沒有開、哪些 profile 先交給代理，以及幾件事在等你 |
| `hermes -p default talaria-focus off` | 暫時關掉 Focus，`on` 再打開 |
| `hermes -p default talaria-focus restart off` | 只關掉自動接續，`on` 再打開 |
| `hermes -p default talaria-focus hand work on` | `work` 這個 profile 的事先交給它的代理，`quiet` 是省掉它處理完和工作做完的回報，`off` 是不再先交給它 |
| `hermes -p default talaria-focus test` | 兩分鐘內送一則測試訊息到你最近用過的對話 |

**暫時關掉。** `off` 幾秒內生效，不用重新啟動。關著時不會有訊息，你的回答不會寫回，也不會自動接續。再執行 `on` 之後，還在等你的事會列在看板上，不會一件件補通知；這段時間做完的工作不補報。

這兩個開關是一般的 Hermes 外掛設定，名稱是 `active` 和 `auto_restart`，會顯示外掛設定的 client 都能放成開關。哪些 profile 先交給代理，寫在設定 `stewards`，用逗號分開；名稱後面加 `:quiet` 表示省掉代理處理完和工作做完的回報，例如 `work, default:quiet`。所有 profile 都以 `default` 的設定為準。

不要用 `hermes plugins disable` 來做這件事：執行中的 gateway 要重新啟動才會停用外掛。

## 移除

```sh
hermes -p default talaria-focus uninstall
```

這會從每個 profile 移除外掛，連同它的看板、訂閱和資料。已經寫進 Multica 的留言會留著。中途斷了的話，執行它一開始印出的那一行，就會接著移除完。

請用這個指令，不要用 `hermes plugins remove`，後者會留下看板和資料。

## 它在你的機器上做什麼

**在 Hermes 裡。** 它使用這些外掛 hook：`on_kanban_dispatch_tick`、`pre_llm_call`、`pre_tool_call`、`transform_llm_output`、`on_session_end`，以及 `llm_execution` middleware。其餘的事用看板工具和 `hermes`、`multica` 指令完成。它不更改 Hermes 本身。為了找到並讀取存下來的對話，它也會匯入幾個 Hermes 自己的 Python 模組，所以 Hermes 更新後，外掛可能也要跟著更新。

**對你的對話。** 它會讀取對話，確認某件事是不是已經告訴過你。處理你的回答時，它會擋住對話裡的代理，不讓同一個回答再寫一次。它也不讓代理更動「Focus 等你處理」這塊看板。

**模型呼叫。** 它自己的通知不花模型呼叫。`可以`、`ok`、`A` 這類簡短回答也不用。較長、可能是回答的訊息，會由對話的模型做一次小的檢查，判斷是在回哪一題。一則訊息用較長的話回答好幾張工單時，可能每張各檢查一次。檢查的內容包含還在等的問題、助理上一則訊息的結尾和你的訊息。先交給代理處理時，每張卡是那個代理在背景執行一次，用它平常的模型。

**在 Multica 上。** 它使用 `multica` 指令的登入，所以留言會顯示你的名字。它只寫兩種：

- 你的回答，照你的原話。開頭的單號會拿掉，你從問題引用的段落會保留；
- 一句固定的接續請求，寫給代理：`請接續你手上的這一步。`

它不改工單狀態、不合併、不部署。Multica 裡的代理可能因為這些留言而開工，和你自己留言時一樣。

**在 Hermes 看板卡上。** 它把你的回答留成留言，並放行那張卡。只有寫在 `stewards` 裡的 profile，它才會開卡給代理。代理接著在 Multica 或別處做什麼，照它自己的規則和權限。

**資料。** 只有一個資料庫 `focus.db`，放在最上層 Hermes 主目錄（通常是 `~/.hermes`）的 `plugin-data` 底下，它自己的資料夾裡。裡面有標題、問題和你的回答，沒有登入資訊。

**網路。** 除了 `multica` 和模型檢查，它不會把任何東西送到別處。沒有 `multica` 或從沒登入過時，它只處理 Hermes 看板。

## 限制

- **文字目前只有繁體中文。** 簡短回答看得懂中文和英文。
- **對話是透過 Hermes 看板卡找到的，** 除非工單上[寫了對話編號](#在工單上寫對話編號)。從那個對話交代的卡片，要寫到工單的單號，例如 `LAB-12`。沒有這樣的卡，或符合的對話不只一個，就只列在看板。外掛不會猜。
- **工單要寫明需要你。** 要有代理給你的提問卡，或代理的留言提及你、以 `[WAIT-HUMAN]` 開頭或指名問你，或是把工單交給你。只標成 blocked 而沒有這種留言的工單，不會通知。代理自己開的子工單在 in review 時，留言只是順帶提到你的不算，由上面那張工單的代理判斷。
- **提問卡在 Multica 上會維持未回答。** 提問卡（有選項可以點）和其他問題一樣會通知你。你的回答會寫成卡片下面的留言，代理會接著做，但 Multica 仍顯示這張卡未回答，因為它的指令列沒有回答提問卡的功能。覺得礙眼可以在那裡關掉它。
- **專案的 Lead Agent 轉達的決定：** Lead Agent 在問題之後到工單留言，而且工單之後已離開「blocked」或「in review」，才算處理完。在那之前會留在清單上。
- **還有別張卡在進行：** 外掛在一分鐘內才會知道一張卡是哪個對話交代的。不知道，或讀不到看板時，做完的卡片回報時照樣加上那一行。
- **只支援 Hermes 的本機對話。** 從通訊平台回的話不會處理。
- **同一張 Hermes 看板卡第二次問你時：** 你的回答會留在卡上，但要你自己到它的看板放行。
- **先接手的代理和你用同一個 Multica 登入。** 它的留言會顯示你的名字，外掛分不出是你還是它寫的。固定的說明寫了哪些事一定要問你，但外掛沒辦法強制它照做。
- **在 Talaria App 的「最近」頁，** 這種代理正在處理的工單仍然算是卡住。
- **這種代理開的新工單，** 也是透過它的卡片找到對話。代理要在那張卡上寫到單號，固定的說明會請它這樣做。
- **Hermes 會遮掉看板卡留言裡像電話或金鑰的內容。** 發生時回執會告訴你。
- **Gateway 要在執行。** 它停著的時候，不會檢查也不會送出任何東西。
- **只用一個 Multica 登入，** 以及 `multica` 指令目前設定的工作區。
- **不支援 Windows。** 它使用的檔案鎖在 Windows 上沒有。

## 開發

外掛是單純的 Python，只用標準函式庫和 Hermes 提供的東西，不需要 build。

| 檔案 | 內容 |
|---|---|
| `rules.py`、`engine.py`、`links.py` | 什麼事需要你、該怎麼處理、屬於哪個對話 |
| `worker.py` | 背景迴圈 |
| `turns.py`、`answers.py`、`guard.py` | 對話的一輪裡發生什麼事，以及回答怎麼寫回 |
| `multica.py`、`board.py`、`chats.py` | 存取 Multica、Hermes 看板和存下來的對話 |
| `recent.py` | 給 Talaria App 讀的 Multica 近況 |
| `text.py` | 使用者讀到的每一句話 |
| `core.py`、`ledger.py`、`cli.py` | 共用步驟、資料庫和指令 |
| `tests/` | 測試，Hermes 不會載入 |

測試只需要 較新的 Python（在 3.14 和 3.15 上跑過），不需要 Hermes 或 Multica，大約跑一分半鐘：

```sh
python3 -m unittest discover -s tests -t .
```

## 專案狀態

版本 0.1.0，第一個公開版本。在 Hermes 1.1.0 上測試過。

## 致謝

Talaria 的靈感來自 kaishi00 的 iOS 客戶端 [hermes-conduit](https://github.com/kaishi00/hermes-conduit)。它是獨立的專案，對照 Hermes 原生 API 從零實作：沒有共用 hermes-conduit 的程式碼，也不相容 Conduit 的外掛和通訊協定。名稱取自 Hermes 的飛翼涼鞋。[Hermes Agent](https://github.com/NousResearch/hermes-agent) 由 Nous Research 開發。

## 授權

與 [hermes-conduit](https://github.com/kaishi00/hermes-conduit) 相同，採用 [MIT](../LICENSE) 授權。這個外掛沒有內含任何第三方程式碼。
