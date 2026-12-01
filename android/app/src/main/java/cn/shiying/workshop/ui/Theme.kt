package cn.shiying.workshop.ui

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

private val light = lightColorScheme(
    primary = Color(0xFF215A46), onPrimary = Color.White,
    primaryContainer = Color(0xFFD0EADC), onPrimaryContainer = Color(0xFF103629),
    secondary = Color(0xFF506254), secondaryContainer = Color(0xFFD8E7D9), onSecondaryContainer = Color(0xFF192D21),
    background = Color(0xFFF8FAF5), surface = Color(0xFFF8FAF5), onSurface = Color(0xFF19221B),
    surfaceContainer = Color(0xFFEBF0E8), surfaceContainerLow = Color(0xFFF1F5EE),
    surfaceVariant = Color(0xFFDEE7DD), onSurfaceVariant = Color(0xFF3F4C43), outline = Color(0xFF707D73)
)
private val dark = darkColorScheme(
    primary = Color(0xFF9AD5B7), onPrimary = Color(0xFF073828),
    primaryContainer = Color(0xFF184D3A), onPrimaryContainer = Color(0xFFD0EADC),
    secondary = Color(0xFFB5CCBB), secondaryContainer = Color(0xFF35483B), onSecondaryContainer = Color(0xFFD8E7D9),
    background = Color(0xFF101711), surface = Color(0xFF101711), onSurface = Color(0xFFE1EAE1),
    surfaceContainer = Color(0xFF1C251E), surfaceContainerLow = Color(0xFF172019),
    surfaceVariant = Color(0xFF3E4B42), onSurfaceVariant = Color(0xFFBECBC0), outline = Color(0xFF8B9A8D)
)

@Composable
fun WorkshopTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = if (isSystemInDarkTheme()) dark else light, content = content)
}
