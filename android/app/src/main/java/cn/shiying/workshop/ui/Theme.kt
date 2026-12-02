package cn.shiying.workshop.ui

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp

private val light = lightColorScheme(
    primary = Color(0xFF2563EB), onPrimary = Color.White,
    primaryContainer = Color(0xFFDFE9FF), onPrimaryContainer = Color(0xFF1745A1),
    secondary = Color(0xFF5C6678), secondaryContainer = Color(0xFFE8EFFF), onSecondaryContainer = Color(0xFF203D77),
    tertiaryContainer = Color(0xFFFFEDC9), onTertiaryContainer = Color(0xFF754400),
    background = Color(0xFFF5F6F8), onBackground = Color(0xFF181C24), surface = Color.White, onSurface = Color(0xFF181C24),
    surfaceContainer = Color(0xFFEBEEF4), surfaceContainerLow = Color.White, surfaceContainerHigh = Color(0xFFF2F4F8),
    surfaceVariant = Color(0xFFEEF1F6), onSurfaceVariant = Color(0xFF5C6678), outline = Color(0xFF7A8496),
    outlineVariant = Color(0xFFE3E7EF),
    error = Color(0xFFAD3C35), errorContainer = Color(0xFFFBE6E2), onErrorContainer = Color(0xFF862D26)
)
private val dark = darkColorScheme(
    primary = Color(0xFF4F8CFF), onPrimary = Color(0xFF101725),
    primaryContainer = Color(0xFF263A60), onPrimaryContainer = Color(0xFFD5E3FF),
    secondary = Color(0xFF9EA6B5), secondaryContainer = Color(0xFF293856), onSecondaryContainer = Color(0xFFD5E3FF),
    tertiaryContainer = Color(0xFF483A23), onTertiaryContainer = Color(0xFFF3CE91),
    background = Color(0xFF18191D), onBackground = Color(0xFFF0F2F6), surface = Color(0xFF21232A), onSurface = Color(0xFFF0F2F6),
    surfaceContainer = Color(0xFF252832), surfaceContainerLow = Color(0xFF21232A), surfaceContainerHigh = Color(0xFF292C35),
    surfaceVariant = Color(0xFF2C2F3A), onSurfaceVariant = Color(0xFF9EA6B5), outline = Color(0xFF7D8699),
    outlineVariant = Color(0xFF2C2F3A),
    error = Color(0xFFFFA39A), errorContainer = Color(0xFF4B2A2A), onErrorContainer = Color(0xFFFFB7AF)
)

@Composable
internal fun useWorkshopDarkTheme(mode: String?): Boolean = when (mode) {
    "dark" -> true
    "light" -> false
    else -> isSystemInDarkTheme()
}

@Composable
fun WorkshopTheme(darkTheme: Boolean, content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = if (darkTheme) dark else light,
        shapes = Shapes(small = RoundedCornerShape(10.dp), medium = RoundedCornerShape(14.dp),
            large = RoundedCornerShape(20.dp), extraLarge = RoundedCornerShape(24.dp)),
        content = content
    )
}

internal enum class BadgeTone { Neutral, Positive, Attention, Problem }

@Composable
internal fun StatusBadge(label: String, tone: BadgeTone) {
    val colors = MaterialTheme.colorScheme
    val (background, text) = when (tone) {
        BadgeTone.Neutral -> colors.surfaceVariant to colors.onSurfaceVariant
        BadgeTone.Problem -> colors.errorContainer to colors.onErrorContainer
        BadgeTone.Attention -> colors.tertiaryContainer to colors.onTertiaryContainer
        BadgeTone.Positive -> if (colors.background == dark.background) Color(0xFF233C34) to Color(0xFFA6E2C4)
            else Color(0xFFE3F2E9) to Color(0xFF236346)
    }
    Surface(color = background, contentColor = text, shape = MaterialTheme.shapes.small) {
        Text(label, Modifier.padding(horizontal = 9.dp, vertical = 4.dp), style = MaterialTheme.typography.labelMedium)
    }
}
