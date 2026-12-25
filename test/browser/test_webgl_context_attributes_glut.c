/*
 * Copyright 2013 The Emscripten Authors.  All rights reserved.
 * Emscripten is available under two separate licenses, the MIT license and the
 * University of Illinois/NCSA Open Source License.  Both these licenses can be
 * found in the LICENSE file.
 */

#include <GL/glew.h>
#include <GL/glut.h>
#include <emscripten.h>

#include "test_webgl_context_attributes_common.c"

int main(int argc, char *argv[]) {
    // Activate the attributes if any command line argument is given.
    bool attributesActivated = argc > 1;

    checkContextAttributesSupport(); 
    
    unsigned int glutDisplayMode = GLUT_RGBA | GLUT_DOUBLE;
        
    if (attributesActivated) {
      antiAliasingActivated = true;
      glutDisplayMode |= GLUT_MULTISAMPLE;
    }
    
    if (attributesActivated) {
      depthActivated = true;
      glutDisplayMode |= GLUT_DEPTH;
    }
    
    if (attributesActivated) {
      stencilActivated = true;
      glutDisplayMode |= GLUT_STENCIL;
    }
    
    if (attributesActivated) {
      alphaActivated = true;
      glutDisplayMode |= GLUT_ALPHA;
    }
    
    glutInit(&argc, argv);
    glutInitWindowSize(WINDOWS_SIZE, WINDOWS_SIZE);
    glutInitDisplayMode(glutDisplayMode);
    glutCreateWindow("WebGL");
    glutDisplayFunc(draw);  
     
    glewInit();
    initGlObjects();
    
    draw();
    
    return 0;
}
