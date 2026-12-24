import { ref, watch, nextTick, computed } from 'vue'
import mermaid from 'mermaid'
import { useThemeStore } from '../stores/theme'

/**
 * Mermaid 图表渲染 Composable
 *
 * 功能：
 * - 主题配置（深色/浅色模式）
 * - 代码预处理
 * - 图表渲染
 * - 错误处理
 */
export function useMermaidRenderer() {
  const themeStore = useThemeStore()
  const isDark = computed(() => themeStore.isDark)

  /**
   * 获取 Mermaid 主题配置
   */
  const getMermaidTheme = () => {
    if (isDark.value) {
      return {
        theme: 'dark',
        themeVariables: {
          primaryColor: '#b7c8fe',
          primaryTextColor: '#f9fafb',
          primaryBorderColor: '#679efe',
          lineColor: '#3a3b3d',
          secondaryColor: '#679efe',
          tertiaryColor: '#4ed17e',
          background: '#232324',
          mainBkg: '#232324',
          secondBkg: '#151517',
          tertiaryBkg: '#1c1c1e',
          secondaryTextColor: '#e5e7eb',
          tertiaryTextColor: '#adb2b8',
          textColor: '#f9fafb',
          mainContrastColor: '#f9fafb',
          darkTextColor: '#151517',
          border1: '#3a3b3d',
          border2: '#353638',
          arrowheadColor: '#b7c8fe',
          fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', sans-serif",
          fontSize: '14px',
          nodeBorder: '#679efe',
          clusterBkg: '#2c2c2e',
          clusterBorder: '#3a3b3d',
          defaultLinkColor: '#b7c8fe',
          titleColor: '#f9fafb',
          edgeLabelBackground: '#232324',
          actorBorder: '#679efe',
          actorBkg: '#232324',
          actorTextColor: '#f9fafb',
          actorLineColor: '#adb2b8',
          signalColor: '#f9fafb',
          signalTextColor: '#f9fafb',
          labelBoxBkgColor: '#232324',
          labelBoxBorderColor: '#679efe',
          labelTextColor: '#f9fafb',
          loopTextColor: '#f9fafb',
          noteBorderColor: '#679efe',
          noteBkgColor: '#2c2c2e',
          noteTextColor: '#f9fafb',
          activationBorderColor: '#679efe',
          activationBkgColor: '#2c2c2e',
          sequenceNumberColor: '#151517',
          sectionBkgColor: '#2c2c2e',
          altSectionBkgColor: '#1c1c1e',
          sectionBkgColor2: '#151517',
          excludeBkgColor: '#353638',
          taskBorderColor: '#679efe',
          taskBkgColor: '#232324',
          taskTextColor: '#f9fafb',
          taskTextLightColor: '#e5e7eb',
          taskTextOutsideColor: '#f9fafb',
          taskTextClickableColor: '#b7c8fe',
          activeTaskBorderColor: '#679efe',
          activeTaskBkgColor: '#2c2c2e',
          gridColor: '#353638',
          doneTaskBkgColor: '#4ed17e',
          doneTaskBorderColor: '#22c55e',
          critBorderColor: '#ef4444',
          critBkgColor: '#ec1313',
          todayLineColor: '#679efe',
          labelColor: '#151517',
          errorBkgColor: '#ec1313',
          errorTextColor: '#f9fafb',
          classText: '#f9fafb',
          fillType0: '#232324',
          fillType1: '#2c2c2e',
          fillType2: '#1c1c1e',
          fillType3: '#151517',
          fillType4: '#353638',
          fillType5: '#3a3b3d',
          fillType6: '#81858c',
          fillType7: '#adb2b8'
        }
      }
    } else {
      return {
        theme: 'base',
        themeVariables: {
          primaryColor: '#e4edfd',
          primaryTextColor: '#0f1115',
          primaryBorderColor: '#4176e6',
          lineColor: '#d9dde3',
          secondaryColor: '#f1f3f5',
          tertiaryColor: '#e6faed',
          background: '#ffffff',
          mainBkg: '#ffffff',
          secondBkg: '#f9fafb',
          tertiaryBkg: '#eceef0',
          secondaryTextColor: '#61666b',
          tertiaryTextColor: '#81858c',
          textColor: '#0f1115',
          mainContrastColor: '#0f1115',
          darkTextColor: '#ffffff',
          border1: '#e5e7eb',
          border2: '#d9dde3',
          arrowheadColor: '#4176e6',
          fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', sans-serif",
          fontSize: '14px',
          nodeBorder: '#4176e6',
          clusterBkg: '#f9fafb',
          clusterBorder: '#d9dde3',
          defaultLinkColor: '#4176e6',
          titleColor: '#0f1115',
          edgeLabelBackground: '#ffffff',
          actorBorder: '#4176e6',
          actorBkg: '#e4edfd',
          actorTextColor: '#0f1115',
          actorLineColor: '#81858c',
          signalColor: '#0f1115',
          signalTextColor: '#0f1115',
          labelBoxBkgColor: '#e4edfd',
          labelBoxBorderColor: '#4176e6',
          labelTextColor: '#0f1115',
          loopTextColor: '#0f1115',
          noteBorderColor: '#4176e6',
          noteBkgColor: '#f1f3f5',
          noteTextColor: '#61666b',
          activationBorderColor: '#4176e6',
          activationBkgColor: '#e4edfd',
          sequenceNumberColor: '#ffffff',
          sectionBkgColor: '#f9fafb',
          altSectionBkgColor: '#ffffff',
          sectionBkgColor2: '#e4edfd',
          excludeBkgColor: '#eceef0',
          taskBorderColor: '#4176e6',
          taskBkgColor: '#e4edfd',
          taskTextColor: '#0f1115',
          taskTextLightColor: '#61666b',
          taskTextOutsideColor: '#0f1115',
          taskTextClickableColor: '#4176e6',
          activeTaskBorderColor: '#4176e6',
          activeTaskBkgColor: '#f1f3f5',
          gridColor: '#e5e7eb',
          doneTaskBkgColor: '#e6faed',
          doneTaskBorderColor: '#22c55e',
          critBorderColor: '#ef4444',
          critBkgColor: '#fef2f2',
          todayLineColor: '#f59e0b',
          labelColor: '#ffffff',
          errorBkgColor: '#fef2f2',
          errorTextColor: '#b91c1c',
          classText: '#0f1115',
          fillType0: '#e4edfd',
          fillType1: '#f1f3f5',
          fillType2: '#e6faed',
          fillType3: '#fef5e7',
          fillType4: '#e4edfd',
          fillType5: '#eceef0',
          fillType6: '#f1f3f5',
          fillType7: '#e4edfd'
        }
      }
    }
  }

  /**
   * 初始化 Mermaid
   */
  const initializeMermaid = () => {
    mermaid.initialize({
      startOnLoad: false,
      ...getMermaidTheme(),
      securityLevel: 'loose',
      logLevel: 'error',
      flowchart: {
        htmlLabels: true,
        useMaxWidth: true,
        curve: 'basis',
        padding: 20,
        nodeSpacing: 50,
        rankSpacing: 50,
        diagramPadding: 20,
        wrappingWidth: 200
      },
      sequence: {
        diagramMarginX: 50,
        diagramMarginY: 20,
        actorMargin: 50,
        width: 150,
        height: 65,
        boxMargin: 10,
        boxTextMargin: 5,
        noteMargin: 10,
        messageMargin: 35,
        mirrorActors: true,
        bottomMarginAdj: 1,
        useMaxWidth: true,
        rightAngles: false,
        showSequenceNumbers: false,
        wrap: true,
        wrapPadding: 10
      },
      gantt: {
        titleTopMargin: 25,
        barHeight: 20,
        barGap: 4,
        topPadding: 50,
        leftPadding: 75,
        gridLineStartPadding: 35,
        fontSize: 12,
        numberSectionStyles: 4,
        axisFormat: '%Y-%m-%d',
        useMaxWidth: true
      },
      journey: {
        diagramMarginX: 50,
        diagramMarginY: 20,
        actorMargin: 50,
        width: 150,
        height: 65,
        boxMargin: 10,
        useMaxWidth: true
      },
      class: {
        arrowMarkerAbsolute: false,
        useMaxWidth: true
      },
      git: {
        arrowMarkerAbsolute: false,
        useMaxWidth: true
      },
      state: {
        dividerMargin: 10,
        sizeUnit: 5,
        padding: 8,
        textHeight: 10,
        titleShift: -15,
        noteMargin: 10,
        forkWidth: 70,
        forkHeight: 7,
        miniPadding: 2,
        fontSizeFactor: 5.02,
        fontSize: 24,
        labelHeight: 16,
        edgeLengthFactor: '20',
        compositTitleSize: 35,
        radius: 5,
        useMaxWidth: true
      },
      er: {
        diagramPadding: 20,
        layoutDirection: 'TB',
        minEntityWidth: 100,
        minEntityHeight: 75,
        entityPadding: 15,
        stroke: 'gray',
        fill: 'honeydew',
        fontSize: 12,
        useMaxWidth: true
      },
      pie: {
        useMaxWidth: true
      },
      quadrantChart: {
        chartWidth: 500,
        chartHeight: 500,
        titleFontSize: 20,
        titlePadding: 10,
        quadrantPadding: 5,
        xAxisLabelPadding: 5,
        yAxisLabelPadding: 5,
        xAxisLabelFontSize: 16,
        yAxisLabelFontSize: 16,
        quadrantLabelFontSize: 16,
        quadrantTextTopPadding: 5,
        pointTextPadding: 5,
        pointLabelFontSize: 12,
        pointRadius: 5,
        xAxisPosition: 'top',
        yAxisPosition: 'left',
        quadrantInternalBorderStrokeWidth: 1,
        quadrantExternalBorderStrokeWidth: 2
      }
    })
  }

  /**
   * 预处理 Mermaid 代码
   */
  const preprocessMermaidCode = (code: string): string => {
    // 1. 替换中文标点符号
    code = code.replace(/[""'']/g, '"')
    code = code.replace(/（/g, '(').replace(/）/g, ')')
    code = code.replace(/【/g, '[').replace(/】/g, ']')
    code = code.replace(/：/g, ':')
    code = code.replace(/；/g, ';')
    code = code.replace(/，/g, ',')

    // 2. 修复空标签问题
    code = code.replace(/(\bsubgraph\s+\w+)\[""\]/g, '$1[" "]')
    code = code.replace(/(\w+)\[""\]/g, '$1[" "]')

    // 3. 处理节点文本中的特殊字符
    code = code.replace(/\[([^\]]+)\]/g, (match, content) => {
      if (content.startsWith('"') && content.endsWith('"')) return match
      if (/[\\\/\n·•–—\(\)="]/.test(content) || content.includes('\\n')) {
        let fixed = content.replace(/\\n/g, '<br/>')
        fixed = fixed.replace(/"/g, '#quot;')
        return '["' + fixed + '"]'
      }
      return match
    })

    // 4. 移除多余的空行
    code = code.split('\n')
      .map(line => line.trim())
      .filter(line => line.length > 0)
      .join('\n')

    return code
  }

  /**
   * 创建错误提示块
   */
  const createMermaidErrorBlock = (code: string, errorMsg: string): HTMLElement => {
    const div = document.createElement('div')
    div.className = 'mermaid-error-container'
    div.innerHTML = `
      <div class="mermaid-error-header">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="10"></circle>
          <line x1="12" y1="8" x2="12" y2="12"></line>
          <line x1="12" y1="16" x2="12.01" y2="16"></line>
        </svg>
        <span>Mermaid 图表渲染失败</span>
      </div>
      <div class="mermaid-error-message">
        <strong>错误信息:</strong> ${errorMsg}
      </div>
      <details class="mermaid-error-details">
        <summary>查看原始代码</summary>
        <pre><code>${code.replace(/</g, '&lt;').replace(/>/g, '&gt;')}</code></pre>
      </details>
      <div class="mermaid-error-tips">
        <strong>常见问题:</strong>
        <ul>
          <li>检查图表类型声明 (graph, flowchart, sequenceDiagram 等)</li>
          <li>确保节点 ID 不包含特殊字符</li>
          <li>检查箭头语法 (-->, --->, ==>, etc.)</li>
          <li>确保所有引号、括号成对出现</li>
        </ul>
      </div>
    `
    return div
  }

  /**
   * 渲染 Mermaid 图表
   */
  const renderMermaid = async (container?: HTMLElement | null) => {
    await nextTick()

    const targetContainer = container || document.querySelector('.blog-content')
    if (!targetContainer) return

    const mermaidBlocks = targetContainer.querySelectorAll('pre code.language-mermaid')
    if (mermaidBlocks.length === 0) return

    for (let i = 0; i < mermaidBlocks.length; i++) {
      const block = mermaidBlocks[i] as HTMLElement
      const originalCode = block.textContent || ''

      try {
        const code = preprocessMermaidCode(originalCode)
        const div = document.createElement('div')
        div.className = 'mermaid-container'
        div.id = 'mermaid-' + i

        const { svg } = await mermaid.render('mermaid-graph-' + i + '-' + Date.now(), code)
        div.innerHTML = svg
        block.parentElement?.replaceWith(div)
      } catch (e: any) {
        console.warn('Mermaid 图表渲染失败:', e.message, '\n原始代码:', originalCode)
        const errorDiv = createMermaidErrorBlock(originalCode, e.message)
        block.parentElement?.replaceWith(errorDiv)
      }
    }
  }

  // 初始化 Mermaid
  initializeMermaid()

  // 监听主题变化
  watch(isDark, () => {
    initializeMermaid()
    renderMermaid()
  })

  return {
    renderMermaid,
    initializeMermaid
  }
}
